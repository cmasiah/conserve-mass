"""CCP's static data for manufacturing: every blueprint and reaction formula (materials,
products, times, max runs per copy), item names / groups / volumes, and decryptors.

Read straight from CCP's SDE zip (developers.eveonline.com), streaming only the files
needed with HTTP range requests. Stored once and refreshed when CCP publishes a new build.
"""
import asyncio
import json
import logging
import os
import struct
import tempfile
import zlib
from collections.abc import AsyncIterator

from sqlalchemy import delete, insert, select
from sqlalchemy.orm import Session

from app.db import session_scope, utcnow
from app.models import (SdeActivity, SdeBlueprint, SdeCategory, SdeDecryptor, SdeGroup,
                        SdeMaterial, SdePlanet, SdeProduct, SdeSkill, SdeType, SdeTypeMaterial)
from app.services.jump import (SDE_LATEST_URL, SDE_ZIP_URL, _central_dir, _get_json, _set_json,
                               zip_entries)

log = logging.getLogger(__name__)

STATUS_KEY = "mfg:sde_status"
SCHEMA = 5          # bump when the import reads more of CCP's data (2: reprocessing, 3: research times, 4: what everything reprocesses into, 5: planets)
ATTR_POWER_LOAD, ATTR_CPU_LOAD = 15, 49
PI_KEY = "pi:sde"   # {"schematics": {id: {name, cycle, out, qty, in: {item: units}}}, "pins": {type: [kind, m3, CPU, power]}}
PIN_KINDS = {"Command Centers": "command", "Spaceports": "launchpad", "Storage Facilities": "storage",
             "Extractor Control Units": "extractor", "Processors": "factory"}
ACTIVITIES = ("manufacturing", "reaction", "invention", "copying", "research_material", "research_time")
UA = {"User-Agent": "conserve-mass-ops"}

# Decryptor dogma attributes.
ATTR_PROB, ATTR_ME, ATTR_TE, ATTR_RUNS = 1112, 1113, 1114, 1124
# Published values, used if the dogma file can't be read.
DECRYPTOR_FALLBACK = {
    "Accelerant Decryptor": (1.2, 2, 10, 1),
    "Attainment Decryptor": (1.8, -1, 4, 4),
    "Augmentation Decryptor": (0.6, -2, 2, 9),
    "Optimized Attainment Decryptor": (1.9, 1, -2, 2),
    "Optimized Augmentation Decryptor": (0.9, 2, 0, 7),
    "Parity Decryptor": (1.5, 1, -2, 3),
    "Process Decryptor": (1.1, 3, 6, 0),
    "Symmetry Decryptor": (1.0, 1, 8, 2),
}


def status(db: Session) -> dict:
    st = _get_json(db, STATUS_KEY, {})
    st["blueprints"] = db.query(SdeBlueprint).count()
    return st


class RemoteZip:
    """Files out of a remote zip, line by line: byte ranges when the server allows them,
    else the whole zip in a temporary file (deleted afterwards)."""

    def __init__(self, client, url: str, tmp_dir: str | None = None):
        self.client, self.url, self.tmp_dir = client, url, tmp_dir
        self.entries: dict[str, tuple[int, int, int]] = {}
        self.ranged = True
        self.path: str | None = None
        self.zip = None

    async def _rng(self, a: int, b: int) -> bytes:
        r = await self.client.get(self.url, headers=UA | {"Range": f"bytes={a}-{b}"})
        if r.status_code != 206:
            raise LookupError("no range support")
        return r.content

    async def open(self) -> None:
        try:
            head = await self.client.head(self.url, headers=UA)
            head.raise_for_status()
            size = int(head.headers.get("content-length") or 0)
            if not size:
                raise LookupError("unknown size")
            tail_len = min(size, 1 << 17)
            tail = await self._rng(size - tail_len, size - 1)
            cd_off, cd_size, z64 = _central_dir(tail)
            if z64 is not None:
                rec = await self._rng(z64, z64 + 55)
                cd_size, cd_off = struct.unpack("<QQ", rec[40:56])
            start = size - tail_len
            cd = (tail[cd_off - start:cd_off - start + cd_size] if cd_off >= start
                  else await self._rng(cd_off, cd_off + cd_size - 1))
            self.entries = zip_entries(cd)
        except LookupError:
            import zipfile
            self.ranged = False
            fd, self.path = tempfile.mkstemp(suffix=".zip", dir=self.tmp_dir)
            with os.fdopen(fd, "wb") as f:
                async with self.client.stream("GET", self.url, headers=UA) as r:
                    r.raise_for_status()
                    async for chunk in r.aiter_bytes(1 << 20):
                        f.write(chunk)
            self.zip = zipfile.ZipFile(self.path)

    def _find(self, name: str):
        names = self.entries if self.ranged else self.zip.namelist()
        return next((n for n in names if n == name or n.endswith("/" + name)), None)

    async def lines(self, name: str) -> AsyncIterator[str]:
        member = self._find(name)
        if member is None:
            raise FileNotFoundError(f"{name} not in the static data")
        if not self.ranged:
            with self.zip.open(member) as f:
                for raw in f:
                    yield raw.decode("utf-8")
            return
        off, csize, method = self.entries[member]
        local = await self._rng(off, off + 29)
        nlen, xlen = struct.unpack("<HH", local[26:30])
        start = off + 30 + nlen + xlen
        dec = zlib.decompressobj(-15) if method == 8 else None
        buf = b""
        async with self.client.stream("GET", self.url,
                                      headers=UA | {"Range": f"bytes={start}-{start + csize - 1}"}) as r:
            if r.status_code != 206:
                raise LookupError("no range support")
            async for chunk in r.aiter_bytes(1 << 16):
                buf += dec.decompress(chunk) if dec else chunk
                *done, buf = buf.split(b"\n")
                for line in done:
                    yield line.decode("utf-8")
        if dec:
            buf += dec.flush()
        if buf.strip():
            yield buf.decode("utf-8")

    def close(self) -> None:
        if self.zip is not None:
            self.zip.close()
        if self.path and os.path.exists(self.path):
            os.remove(self.path)


async def _rows(z: RemoteZip, name: str) -> AsyncIterator[dict]:
    async for line in z.lines(name):
        if line.strip():
            try:
                yield json.loads(line)
            except ValueError:
                continue


def _en(name) -> str:
    return (name or {}).get("en") if isinstance(name, dict) else (name or "")


async def latest_build(client) -> int | None:
    r = await client.get(SDE_LATEST_URL, headers=UA)
    r.raise_for_status()
    for line in r.text.splitlines():
        row = json.loads(line) if line.strip() else {}
        if row.get("_key") == "sde":
            return row.get("buildNumber")
    return None


async def import_sde(force: bool = False) -> dict:
    """Download and store the manufacturing static data. Returns counts."""
    import httpx

    from app.config import get_settings
    with session_scope() as db:
        old = _get_json(db, STATUS_KEY, {})
        _set_json(db, STATUS_KEY, dict(old, state="running", step="checking"))
        db.commit()
    z = None
    try:
        async with httpx.AsyncClient(timeout=300, follow_redirects=True) as client:
            build = await latest_build(client)
            if not build:
                raise ValueError("no SDE build number")
            with session_scope() as db:
                have = db.query(SdeBlueprint).count()
            if not force and old.get("build") == build and have:
                with session_scope() as db:
                    _set_json(db, STATUS_KEY, dict(old, state="done"))
                    db.commit()
                return {"skipped": True, "build": build}
            z = RemoteZip(client, SDE_ZIP_URL.format(build=build), str(get_settings().config_dir))
            await z.open()

            async def step(label):
                with session_scope() as db:
                    _set_json(db, STATUS_KEY, dict(old, state="running", step=label, build=build))
                    db.commit()

            await step("categories")
            cats = {r["_key"]: _en(r.get("name")) async for r in _rows(z, "categories.jsonl")}
            await step("groups")
            groups = {r["_key"]: (_en(r.get("name")), r.get("categoryID"))
                      async for r in _rows(z, "groups.jsonl")}
            await step("item types")
            types = []
            pi_pins: dict[str, list] = {}
            async for r in _rows(z, "types.jsonl"):
                gid = r.get("groupID")
                kind = PIN_KINDS.get((groups.get(gid) or ("", None))[0] or "")
                if kind:
                    pi_pins[str(r["_key"])] = [kind, float(r.get("capacity") or 0)]
                types.append({"type_id": r["_key"], "name": (_en(r.get("name")) or "")[:160],
                              "group_id": gid, "category_id": (groups.get(gid) or (None, None))[1],
                              "volume": r.get("volume"),
                              "packaged_volume": r.get("packagedVolume") or r.get("repackagedVolume"),
                              "portion_size": r.get("portionSize") or 1,
                              "meta_group_id": r.get("metaGroupID"), "tech_level": r.get("techLevel"),
                              "market_group_id": r.get("marketGroupID"),
                              "published": bool(r.get("published"))})
            await step("blueprints")
            bps, acts, mats, prods, skills = [], [], [], [], []
            async for r in _rows(z, "blueprints.jsonl"):
                bid = r["_key"]
                bps.append({"blueprint_type_id": bid, "max_runs": r.get("maxProductionLimit") or 1})
                for act, a in (r.get("activities") or {}).items():
                    if act not in ACTIVITIES:
                        continue
                    acts.append({"blueprint_type_id": bid, "activity": act, "time": a.get("time") or 0})
                    seen = set()
                    for m in a.get("materials") or []:
                        if m["typeID"] in seen:
                            continue
                        seen.add(m["typeID"])
                        mats.append({"blueprint_type_id": bid, "activity": act,
                                     "type_id": m["typeID"], "quantity": m["quantity"]})
                    # CCP's data sometimes lists the same product or skill twice for one
                    # blueprint activity: keep one (the highest skill level).
                    seen_p = set()
                    for p in a.get("products") or []:
                        if p["typeID"] in seen_p:
                            continue
                        seen_p.add(p["typeID"])
                        prods.append({"blueprint_type_id": bid, "activity": act,
                                      "type_id": p["typeID"], "quantity": p["quantity"],
                                      "probability": p.get("probability")})
                    levels: dict[int, int] = {}
                    for s in a.get("skills") or []:
                        levels[s["typeID"]] = max(levels.get(s["typeID"], 0), s["level"])
                    skills.extend({"blueprint_type_id": bid, "activity": act, "skill_id": k,
                                   "level": v} for k, v in levels.items())
            # The eight invention decryptors (CCP's group for them is "Generic Decryptor"; the
            # older "Decryptors - <race>" groups hold the Tech III ones). Matched by name too.
            dec_group = {gid for gid, (n, _c) in groups.items() if n in ("Decryptors", "Generic Decryptor")}
            dec_types = {t["type_id"]: t["name"] for t in types if t["published"]
                         and (t["group_id"] in dec_group or t["name"] in DECRYPTOR_FALLBACK)}
            decryptors = {}
            if dec_types:
                await step("decryptors")
                try:
                    async for r in _rows(z, "typeDogma.jsonl"):
                        if str(r["_key"]) in pi_pins:            # what the structure takes of a command center
                            attrs = {a["attributeID"]: a["value"] for a in r.get("dogmaAttributes") or []}
                            if attrs.get(ATTR_CPU_LOAD) is not None and attrs.get(ATTR_POWER_LOAD) is not None:
                                pi_pins[str(r["_key"])] += [attrs[ATTR_CPU_LOAD], attrs[ATTR_POWER_LOAD]]
                        if r["_key"] in dec_types:
                            attrs = {a["attributeID"]: a["value"] for a in r.get("dogmaAttributes") or []}
                            decryptors[r["_key"]] = (attrs.get(ATTR_PROB, 1.0), int(attrs.get(ATTR_ME, 0)),
                                                     int(attrs.get(ATTR_TE, 0)), int(attrs.get(ATTR_RUNS, 0)))
                except (FileNotFoundError, LookupError) as e:
                    log.info("Decryptor dogma unavailable (%s); using published values", e)
            for tid, name in dec_types.items():
                if tid not in decryptors or decryptors[tid] == (1.0, 0, 0, 0):
                    if name in DECRYPTOR_FALLBACK:
                        decryptors[tid] = DECRYPTOR_FALLBACK[name]
            # What everything reprocesses into: unrefined reaction products (alchemy), and the
            # ore and loot a reprocessing haul job turns into minerals.
            reproc = []
            if types:
                await step("reprocessing")
                try:
                    async for r in _rows(z, "typeMaterials.jsonl"):
                        for m in r.get("materials") or []:
                            reproc.append({"type_id": r["_key"], "material_type_id": m["materialTypeID"],
                                           "quantity": m["quantity"]})
                except (FileNotFoundError, LookupError) as e:
                    log.info("Reprocessing data unavailable (%s)", e)
            planets = []
            schematics: dict[str, dict] = {}
            await step("planets")
            try:
                async for r in _rows(z, "planetSchematics.jsonl"):
                    goods = r.get("types") or []
                    made = next((g for g in goods if not g.get("isInput")), None)
                    if made:
                        schematics[str(r["_key"])] = {
                            "name": _en(r.get("name")) or "", "cycle": r.get("cycleTime") or 0, "out": made["_key"], "qty": made["quantity"],
                            "in": {str(g["_key"]): g["quantity"] for g in goods if g.get("isInput")}}
                async for r in _rows(z, "mapPlanets.jsonl"):
                    if r.get("celestialIndex"):
                        planets.append({"planet_id": r["_key"], "number": r["celestialIndex"], "radius": r.get("radius")})
            except (FileNotFoundError, LookupError, KeyError) as e:
                log.info("Planet data unavailable (%s)", e)
        await step("saving")
        # Tens of thousands of rows in one transaction: on a worker thread, so pages, the bot
        # and the other syncs keep running meanwhile.
        n = await asyncio.to_thread(store, cats, groups, types, bps, acts, mats, prods, skills,
                                    {t: (dec_types[t],) + v for t, v in decryptors.items()}, reproc,
                                    planets, {"schematics": schematics, "pins": pi_pins} if schematics else None)
        with session_scope() as db:
            _set_json(db, STATUS_KEY, {"state": "done", "build": build,
                                       "finished": utcnow().isoformat(), **n})
            db.commit()
        return n
    except Exception as e:  # noqa: BLE001 — shown on the settings page
        log.exception("Static data import failed")
        with session_scope() as db:
            _set_json(db, STATUS_KEY, dict(old, state="failed", error=str(e)[:200]))
            db.commit()
        return {"error": str(e)}
    finally:
        if z is not None:
            z.close()


def store(cats, groups, types, bps, acts, mats, prods, skills, decryptors, reproc=(), planets=(), pi=None) -> dict:
    """Replace the static data in one short transaction."""
    with session_scope() as db:
        for model in (SdeCategory, SdeGroup, SdeType, SdeBlueprint, SdeActivity, SdeMaterial,
                      SdeProduct, SdeSkill, SdeDecryptor, SdeTypeMaterial):
            db.execute(delete(model))

        def put(model, rows):
            for i in range(0, len(rows), 2000):
                db.execute(insert(model), rows[i:i + 2000])
        put(SdeCategory, [{"category_id": k, "name": (v or "")[:120]} for k, v in cats.items()])
        put(SdeGroup, [{"group_id": k, "name": (n or "")[:120], "category_id": c or 0}
                       for k, (n, c) in groups.items()])
        put(SdeType, types)
        put(SdeBlueprint, bps)
        put(SdeActivity, acts)
        put(SdeMaterial, mats)
        put(SdeProduct, prods)
        put(SdeSkill, skills)
        put(SdeDecryptor, [{"type_id": t, "name": v[0][:120], "probability": v[1], "me": v[2],
                            "te": v[3], "runs": v[4]} for t, v in decryptors.items()])
        put(SdeTypeMaterial, list(reproc))
        if planets:                                      # (kept as they were when CCP's file could not be read)
            db.execute(delete(SdePlanet))
            put(SdePlanet, list(planets))
        if pi:
            _set_json(db, PI_KEY, pi)
        db.commit()
    from app.services import mfg
    mfg.clear_caches()
    return {"types": len(types), "blueprints": len(bps), "decryptors": len(decryptors),
            "reprocessing": len({r["type_id"] for r in reproc}), "schema": SCHEMA}


async def ensure_sde() -> None:
    """Hourly: refresh when CCP publishes a new build (one small request otherwise)."""
    with session_scope() as db:
        st = _get_json(db, STATUS_KEY, {})
    if st.get("state") == "running":
        return
    # An update that reads more of the static data imports it again once.
    await import_sde(force=bool(st.get("blueprints")) and st.get("schema", 1) < SCHEMA)


def run_in_background() -> asyncio.Task:
    return asyncio.get_running_loop().create_task(import_sde(force=True))


def find_blueprint_for(db: Session, product_type_id: int) -> tuple[int, str, int] | None:
    """(blueprint type, activity, units per run) that makes this item, manufacturing or reaction."""
    row = db.execute(select(SdeProduct.blueprint_type_id, SdeProduct.activity, SdeProduct.quantity)
                     .where(SdeProduct.type_id == product_type_id,
                            SdeProduct.activity.in_(("manufacturing", "reaction")))).first()
    return (row[0], row[1], row[2]) if row else None
