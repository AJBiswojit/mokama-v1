# Synthetic location fixture (tests only)

Every code and name in this directory is invented. The manifest is marked
`"synthetic": true`, so the importer refuses it unless `--allow-synthetic` is
given, and that flag is refused when `APP_ENV=prod`. Production geography must
come from a verified LGD export (see `docs/DATA_IMPORT.md`).
