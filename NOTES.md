# NS-3 Implementation Notes

## Summary
Implemented NS-3 (entries, names and aliases) on top of NS-1 (signed source) and NS-2 (LAZY split) changes merged from `catalogue-mvp` branch. Resolved conflicts in three files:
- `src/gbserver/build/space.py`
- `src/gbserver/catalogue/pool.py`
- `src/gbserver/catalogue/resolver.py`

## Changes Made

### src/gbserver/build/space.py
- Updated `_set_catalogues` to use catalogue-mvp's docstring (record phase eager, trees lazy)
- Parse `catalogue_mappings` from space config
- Create `CataloguePool` with `mappings=space_mappings`
- Call `pool.load_records()` before `SpaceURI.set_catalogues(pool)` — this is the NS-2/NS-3 integration point where record phase runs at space load

### src/gbserver/catalogue/pool.py
- Added `space_mappings` and `mappings` fields (NS-4 mappings support)
- Added `_records: Dict[CatalogueEntry, CatalogueRecord]` for NS-2 record phase caching
- Updated `__init__` to initialize both mappings and `_records`
- Updated `_derive` to copy `space_mappings`, `_records`, and all cache dicts
- Added `load_records()` method (from catalogue-mvp): runs `open_record` for every entry, checks reserved name `gb`, duplicate keys
- Updated `with_recorded_commits` to use `catalogue_key(entry)` and call `load_records()` after restoring `_records`
- Updated `_open` to use `catalogue_key(entry)` for cache lookup, derive key for keyless entries via `_derived_key`
- Added `_derived_key` method: gets key from record's `catalogue` or tree's `catalogue.yaml`, checks reserved/taken
- Updated `_lookup_recipe` to use `catalogue_key(space_entry)` for cache lookup
- Updated `lookup` to use `entry.key` for error messages (consistent with `catalogue_key`)

### src/gbserver/catalogue/resolver.py
- Added import of `same_source` from `gbcommon.catalogue.source` (NS-1)
- Kept import of `check_record_identity` from config (NS-3)
- Added `_signers_for_source`, `_no_source_error` functions (from catalogue-mvp, NS-1)
- Updated `_record_git` for policy "off": fetch tree eagerly, build record, call `check_record_identity`, return `CatalogueRecord`
- Updated `_check_record`:
  - Parse record first to read `source`
  - Scope signers by source using `_signers_for_source`
  - Fail v1 records (no source) with `_no_source_error()`
  - Fail if no signer scoped to record's source
  - Verify signature with scoped signers
  - Call `check_record_identity(entry, record)` after successful verification (NS-3)
  - Check version/commit match

### src/gbserver/catalogue/config.py (existing, no conflicts)
- `CatalogueEntry` model with `name`, `catalogue`, `source` fields
- `key` property returns `name` or `catalogue`
- `check_record_identity(entry, record)` validates:
  - Record's `catalogue` matches entry's `catalogue` (if given) or `name` (if local key)
  - Record's `source` matches entry's `source` (if given) or entry's `name` (if alias by source URI)
  - Refuses reserved name `gb`
  - Provides alias hint: "to alias it, add catalogue: <name>"
- `parse_catalogue_entries` validates entries, checks duplicate keys, reserved name
- `catalogue_key(entry)` helper returns `name` or `catalogue` or `uri`

### src/gbcli/commands/command_catalogue.py (existing, no conflicts)
- `add` command: writes `catalogue` and `source` from record, refuses taken key or `gb`
- `update` command: keeps key, refuses changed name or source
- `--as` option: local name or source URI for aliasing

## Integration Points
1. **NS-1 (signed source)**: Resolver reads `record.source` directly (not `getattr` fallback). Signers scoped by source via `_signers_for_source`. v1 records refused under `fail`.
2. **NS-2 (LAZY split)**: `CataloguePool.load_records()` runs record phase for all entries at space load. Trees fetched only when `validate()` or a build resolves a step.
3. **NS-3 (names/aliases)**: `check_record_identity` called after signature verification in resolver. Duplicate key check in `parse_catalogue_entries` (parse time) and `load_records` (load time). Key derivation for keyless entries in `_derived_key`.

## Known Issues / Test Failures (Pre-merge)
1. "record names catalogue acme-eval" when space entry name is 'acme' — A5 check must apply only to explicit mapping target, not every entry whose name differs from record's catalogue
2. "unknown keys in catalogues entry: ['catalogue']" for catalogue entries inside a recipe — recipes must accept new entry fields

## Next Steps (NS-4)
- Namespace resolution and mappings (`lookup(ns, name, major)`)
- `--catalogue` flag and `--disambiguate-by-commit`
- Lineage with mapping origin
- Recipe integration (RCP-1, RCP-2, RCP-3)
- Mirrors (T4)
- CLI `gb catalogue map/unmap`

## Test Command
```bash
PYTHONPATH=src .venv/bin/python -m pytest test/unit/catalogue test/unit/gbcli/commands/test_command_catalogue.py test/unit/commands/test_space_snapshot.py -q
```