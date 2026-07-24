"""
clob_inspector.py — Variance 360 CLOB Inspector.

For a table's CLOB columns:
  1. discover      — list CLOB columns (ALL_TAB_COLUMNS)
  2. blob metadata — count, length min/max/avg/mode, uniformity, truncated
  3. parse spec    — lift SUBSTR(clob, pos, len) expressions from
                     legacy_lineage.stg1_to_stg2_transform (the ETL's own
                     parsing logic is the ground truth)
  4. field profile — VALIDATE_CONVERSION census + deviation per parsed field,
                     computed INSIDE the CLOB
  5. gaps          — byte regions covered by no transform, with non-blank
                     counts (unknown data riding in the record)

Results -> recon_clob_profile / recon_clob_fields (SILVER), evidence-tagged.

Usage:
    python -m ingestion.clob_inspector --data-source PBDW \\
        --table STG1_FIS_ACCOUNT_FEE_BLOCKS [--clob BLOCK_CLOB]
"""
from __future__ import annotations

import argparse
import datetime as dt
import logging
import re
import sys
from collections import Counter

from ingestion.variance_engine import (
    _catalog, _source_conn, _qual, _col_types, _phys, _oracle_mask,
    _DEFAULT_MASKS, load_dictionary,
)

log = logging.getLogger("cp.variance.clob")

_SUBSTR_RE = re.compile(
    r"SUBSTR\s*\(\s*([A-Z0-9_\.\"]+)\s*,\s*(\d+)\s*,\s*(\d+)\s*\)",
    re.IGNORECASE)


# ---------------------------------------------------------------------------
def discover_clobs(scur, qtab):
    ctypes = _col_types(scur, qtab)
    return [c for c, t in ctypes.items() if "LOB" in (t or "").upper()]


def blob_metadata(scur, qtab, clob_col):
    scur.execute(f"""
        SELECT COUNT(*), MIN(l), MAX(l), ROUND(AVG(l), 1),
               STATS_MODE(l),
               ROUND(100 * SUM(CASE WHEN l = STATS_MODE(l) OVER ()
                     THEN 1 ELSE 0 END) / NULLIF(COUNT(*), 0), 2)
        FROM (SELECT DBMS_LOB.GETLENGTH("{clob_col}") l,
                     STATS_MODE(DBMS_LOB.GETLENGTH("{clob_col}"))
                       OVER () sm
              FROM {qtab}
              WHERE "{clob_col}" IS NOT NULL)""")
    cnt, lmin, lmax, lavg, lmode, uni = scur.fetchone()
    scur.execute(f"""
        SELECT COUNT(*) FROM {qtab}
        WHERE "{clob_col}" IS NOT NULL
          AND DBMS_LOB.GETLENGTH("{clob_col}") < :m""", m=lmode)
    truncated = scur.fetchone()[0]
    structure = ("FIXED_WIDTH" if uni and uni >= 95
                 else "TEXT" if lmax and lmin and lmax > 4 * max(lmin, 1)
                 else "UNKNOWN")
    return dict(blob_count=cnt, len_min=lmin, len_max=lmax, len_avg=lavg,
                len_mode=lmode, len_uniform_pct=uni,
                truncated_cnt=truncated, structure=structure)


# ---------------------------------------------------------------------------
def parse_spec_from_lineage(ccur, data_source, stg1_table, clob_col):
    """[(target_stg2_column, pos, len)] lifted from stg1_to_stg2_transform."""
    ccur.execute("""
        SELECT stg2_source_column, stg1_to_stg2_transform
        FROM legacy_lineage
        WHERE NVL(data_source, 'PBDW') = :ds
          AND UPPER(stg1_source_table) = UPPER(:t)
          AND UPPER(stg1_source_column) = UPPER(:c)
          AND stg1_to_stg2_transform IS NOT NULL""",
        {"ds": data_source, "t": stg1_table, "c": clob_col})
    spec, unresolved = [], []
    for target, transform in ccur.fetchall():
        text = transform.read() if hasattr(transform, "read") else str(transform)
        m = _SUBSTR_RE.search(text or "")
        if m and clob_col.upper() in m.group(1).upper():
            spec.append((target, int(m.group(2)), int(m.group(3))))
        else:
            unresolved.append(target)
    spec.sort(key=lambda x: x[1])
    return spec, unresolved


def find_gaps(spec, record_len):
    """Byte regions covered by no field."""
    covered = [False] * (record_len + 1)
    for _, pos, ln in spec:
        for i in range(pos, min(pos + ln, record_len + 1)):
            covered[i] = True
    gaps, start = [], None
    for i in range(1, record_len + 1):
        if not covered[i] and start is None:
            start = i
        elif covered[i] and start is not None:
            gaps.append((start, i - 1))
            start = None
    if start is not None:
        gaps.append((start, record_len))
    return gaps


# ---------------------------------------------------------------------------
def profile_fields(scur, qtab, clob_col, spec, gaps, masks, sample_rows=0):
    """Census per parsed field (and per gap region) inside the CLOB."""
    src = (f"(SELECT * FROM {qtab} WHERE ROWNUM <= {sample_rows})"
           if sample_rows else qtab)
    results = []
    items, manifest = [], []

    def add(field, pos, ln, target):
        v = f'TRIM(DBMS_LOB.SUBSTR("{clob_col}", {ln}, {pos}))'
        num = f"VALIDATE_CONVERSION({v} AS NUMBER)"
        probes = {
            "TOTAL": "COUNT(*)",
            "NONNULL": f"COUNT({v})",
            "NUM_OK": f"SUM(CASE WHEN {v} IS NOT NULL THEN {num} ELSE 0 END)",
            "MEAN": f"AVG(TO_NUMBER({v} DEFAULT NULL ON CONVERSION ERROR))",
            "STDDEV": f"STDDEV(TO_NUMBER({v} DEFAULT NULL ON CONVERSION ERROR))",
        }
        for i, mk in enumerate(masks[:4]):
            probes[f"DT{i}"] = (f"SUM(CASE WHEN {v} IS NOT NULL THEN "
                                f"VALIDATE_CONVERSION({v} AS DATE, '{mk}') "
                                f"ELSE 0 END)")
        probes["FLAG"] = (f"SUM(CASE WHEN UPPER({v}) IN ('Y','N') "
                          f"THEN 1 ELSE 0 END)")
        for name, expr in probes.items():
            alias = f"P{len(manifest)}"
            items.append(f"{expr} AS {alias}")
            manifest.append((field, pos, ln, target, name))

    for target, pos, ln in spec:
        add(target, pos, ln, target)
    for g0, g1 in gaps:
        if g1 - g0 >= 1:                       # skip 1-byte slivers
            add(f"BYTES_{g0}_{g1}", g0, g1 - g0 + 1, None)

    if not manifest:
        return results
    scur.execute("SELECT " + ", ".join(items) + f" FROM {src}")
    row = scur.fetchone()
    stats = {}
    for (field, pos, ln, target, name), val in zip(manifest, row):
        stats.setdefault(field, {"pos": pos, "len": ln,
                                 "target": target})[name] = val

    for field, st in stats.items():
        nn = st.get("NONNULL") or 0
        total = st.get("TOTAL") or 0
        pct = lambda k: 100.0 * (st.get(k) or 0) / nn if nn else 0.0
        best_date, best_mask = 0.0, None
        for i, mk in enumerate(masks[:4]):
            if pct(f"DT{i}") > best_date:
                best_date, best_mask = pct(f"DT{i}"), mk
        if field.startswith("BYTES_"):
            inferred, conf = "UNKNOWN", 0.0
            risk = "UNMAPPED_DATA" if nn else None
            verdict = (f"no transform reads bytes {st['pos']}-"
                       f"{st['pos']+st['len']-1}; non-blank in {nn:,} blobs"
                       if nn else "filler (blank)")
        elif pct("FLAG") >= 98:
            inferred, conf, risk, verdict = "BOOLEAN_FLAG", pct("FLAG"), None, ""
        elif best_date >= 98:
            inferred, conf = f"DATE:{best_mask}", best_date
            risk = "CAST_UNSAFE" if conf < 100 else None
            verdict = f"{round(nn*(100-conf)/100):,} values fail mask" \
                if risk else ""
        elif pct("NUM_OK") >= 98:
            inferred, conf = "DECIMAL", pct("NUM_OK")
            risk = "CAST_UNSAFE" if conf < 100 else None
            verdict = f"{round(nn*(100-conf)/100):,} values fail NUMBER" \
                if risk else ""
        else:
            inferred, conf, risk, verdict = "STRING", 100.0, None, ""
        results.append(dict(
            field_name=field, pos_start=st["pos"], pos_len=st["len"],
            target_column=st["target"], inferred_type=inferred,
            conformance_pct=round(conf, 2), nonnull_rows=nn, total_rows=total,
            bad_rows=round(nn * (100 - conf) / 100) if conf < 100 else 0,
            mean_val=st.get("MEAN"), stddev_val=st.get("STDDEV"),
            date_mask=best_mask if inferred.startswith("DATE") else None,
            risk=risk, verdict=verdict))
    return results


# ---------------------------------------------------------------------------
def inspect(data_source, table, clob=None, sample_rows=0, run_id=None):
    run_id = run_id or f"CLB{dt.datetime.now():%Y%m%d_%H%M%S}"
    cconn = _catalog()
    ccur = cconn.cursor()
    ccur.execute("""INSERT INTO recon_runs
        (run_id, data_source, run_type, scope, status, step)
        VALUES (:1, :2, 'CLOB', :3, 'RUNNING', 'discovering CLOB columns')""",
        [run_id, data_source, table])
    cconn.commit()
    try:
        dictionary = load_dictionary(ccur)
        masks = list(_DEFAULT_MASKS)
        for raw, _ in dictionary.values():
            m = _oracle_mask(raw)
            if m and m not in masks:
                masks.append(m)

        sconn, own = _source_conn(data_source)
        scur = sconn.cursor()
        qtab = _phys(_qual(data_source, "STG1", table))
        _col_types(scur, qtab)          # populates resolution cache
        qtab = _phys(qtab)
        clobs = [clob.upper()] if clob else discover_clobs(scur, qtab)
        if not clobs:
            raise RuntimeError(f"no CLOB columns in {qtab}")
        log.info("CLOB columns in %s: %s", qtab, clobs)

        for cc in clobs:
            ccur.execute("UPDATE recon_runs SET step = :s WHERE run_id = :r",
                         {"s": f"inspecting {cc}", "r": run_id})
            cconn.commit()
            meta = blob_metadata(scur, qtab, cc)
            spec, unresolved = parse_spec_from_lineage(
                ccur, data_source, table, cc)
            gaps = (find_gaps(spec, int(meta["len_mode"]))
                    if spec and meta["len_mode"] else [])
            gaps_note = ",".join(f"{a}-{b}" for a, b in gaps) or None
            ccur.execute("""INSERT INTO recon_clob_profile
                (run_id, data_source, table_name, column_name, blob_count,
                 len_min, len_max, len_avg, len_mode, len_uniform_pct,
                 truncated_cnt, structure, spec_fields, spec_resolved,
                 spec_coverage_bytes, unmapped_regions,
                 referenced_by_transform)
                VALUES (:1,:2,:3,:4,:5,:6,:7,:8,:9,:10,:11,:12,:13,:14,
                        :15,:16,:17)""",
                [run_id, data_source, table, cc, meta["blob_count"],
                 meta["len_min"], meta["len_max"], meta["len_avg"],
                 meta["len_mode"], meta["len_uniform_pct"],
                 meta["truncated_cnt"], meta["structure"],
                 len(spec) + len(unresolved), len(spec),
                 sum(ln for _, _, ln in spec), gaps_note,
                 "Y" if (spec or unresolved) else "N"])
            cconn.commit()
            log.info("%s: %s, len mode %s (%.1f%% uniform), spec %d/%d, "
                     "gaps %s", cc, meta["structure"], meta["len_mode"],
                     meta["len_uniform_pct"] or 0, len(spec),
                     len(spec) + len(unresolved), gaps_note)
            if meta["structure"] == "FIXED_WIDTH" and spec:
                fields = profile_fields(scur, qtab, cc, spec, gaps,
                                        masks, sample_rows)
                for f in fields:
                    ccur.execute("""INSERT INTO recon_clob_fields
                        (run_id, table_name, clob_column, field_name,
                         pos_start, pos_len, target_column, inferred_type,
                         conformance_pct, nonnull_rows, total_rows, bad_rows,
                         mean_val, stddev_val, date_mask, risk, verdict)
                        VALUES (:1,:2,:3,:4,:5,:6,:7,:8,:9,:10,:11,:12,
                                :13,:14,:15,:16,:17)""",
                        [run_id, table, cc, f["field_name"], f["pos_start"],
                         f["pos_len"], f["target_column"], f["inferred_type"],
                         f["conformance_pct"], f["nonnull_rows"],
                         f["total_rows"], f["bad_rows"], f["mean_val"],
                         f["stddev_val"], f["date_mask"], f["risk"],
                         f["verdict"]])
                cconn.commit()
                log.info("  %d fields profiled inside %s", len(fields), cc)
        if own:
            sconn.close()
        ccur.execute("""UPDATE recon_runs SET status = 'COMPLETE',
            finished_at = SYSTIMESTAMP, step = 'done' WHERE run_id = :r""",
            {"r": run_id})
        cconn.commit()
    except Exception as e:                                  # noqa: BLE001
        log.exception("clob inspect failed")
        ccur.execute("""UPDATE recon_runs SET status = 'FAILED',
            error_text = :e, finished_at = SYSTIMESTAMP
            WHERE run_id = :r""", {"e": str(e)[:1900], "r": run_id})
        cconn.commit()
    return run_id


def main():
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-source", default="PBDW")
    ap.add_argument("--table", required=True)
    ap.add_argument("--clob", default=None)
    ap.add_argument("--sample-rows", type=int, default=0)
    args = ap.parse_args()
    rid = inspect(args.data_source, args.table, args.clob, args.sample_rows)
    print(f"run {rid}")


if __name__ == "__main__":
    sys.exit(main())
