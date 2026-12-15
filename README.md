# Truck Alerts maps

Offline map and routing packs, one per US state, for the Truck Alerts Android app.
The app downloads them itself (Settings → Map states). Each state is a GitHub release
tagged `pack-<state>` holding `<state>.json` (manifest) plus the map, routing and asset files.

Built by the **Map packs** workflow (Actions → Map packs → Run workflow, states `all` or
`virginia,north-carolina`). States are listed in `states.json`.

Map data © OpenStreetMap contributors, available under the
[Open Database License](https://opendatacommons.org/licenses/odbl/). Basemap tiles from
[Protomaps](https://protomaps.com). Routing graph built with [Valhalla](https://github.com/valhalla/valhalla).
Fonts: Noto Sans (SIL Open Font License).
