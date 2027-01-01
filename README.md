# Wheel Monk maps

Offline map and routing packs, one per US state, for the Wheel Monk Android app.
The app downloads them itself (Settings → Map states). Each state is a GitHub release
tagged `pack-<state>` holding `<state>.json` (manifest) plus the map, routing, search and asset files.

The routing and search files are zipped, and the app unpacks them. The map is zoomed out for the state's whole box but
has streets only for the state and 10 miles around it (`scripts/trim_map.py`; outlines in `state-outlines.txt`, the same as the app's).

`search.sqlite` is the offline destination search (towns, places, addresses, streets), built by
`scripts/build_search.py`. Try it on the sample: `python3 scripts/build_search.py scripts/testdata/sample.geojsonseq /tmp/s.sqlite`.

`crash_hotspots.json` lists the roads that are at least twice as dangerous as the national average, in stretches of
about 10 miles (longer on quiet roads): fatal crashes of the last 5 years (NHTSA's Fatality Analysis Reporting System) per mile driven
(traffic counts from FHWA's Highway Performance Monitoring System), on everything from interstates to minor collectors.
Stretches with few crashes are pulled toward the average, so one crash on a quiet road doesn't list it. Built by
`scripts/build_hotspots.py`, once a year, by the **Crash hotspots** workflow (Actions → Crash hotspots → Run workflow),
without rebuilding the maps. The file has road names and lines only, no counts or rates.

`alpr_cameras.json` lists automated license plate reader (ALPR) cameras: OpenStreetMap nodes tagged
`surveillance:type=ALPR`, the cameras [DeFlock](https://deflock.me) maps. Built by `scripts/build_cameras.py`
from each state's extract during a map build, and refreshed every week (from fresh state extracts) by the
**ALPR cameras** workflow (Actions → ALPR cameras → Run workflow), without rebuilding the maps.
Each camera keeps its position, the way it faces, operator and maker. A second list in the file, `surveillance`, has the
ordinary outdoor cameras (`man_made=surveillance`), which the app only marks on the route card's height chart.

**Backup:** the same workflow keeps `<state>-alpr-backup.json` files in the `alpr-backup` release. They hold every camera
ever seen in the state, with the dates it was first and last seen, and keep cameras even after they disappear from
OpenStreetMap, so the app can switch to them if the live list is ever lost (Settings → Preferences → License plate
cameras). If a state's live count suddenly drops by more than 30%, the workflow keeps the old list in the map pack.

`cell_coverage.bin` says where AT&T, Verizon and T-Mobile phones get a signal in a moving
vehicle, on a grid of about 200 m squares over the state, from the FCC National Broadband Map (each
carrier's own 4G LTE and 5G coverage filings, H3 hexagons; `scripts/build_coverage.py`). The app uses it to
warn about dead zones on a planned route. It's built by the **Cell coverage** workflow (monthly, and
Actions → Cell coverage → Run workflow), which needs a free FCC API sign-in saved as the repository
secrets `FCC_USERNAME` and `FCC_API_TOKEN` (made at https://broadbandmap.fcc.gov, Manage API Access).
Try it without the FCC: see the local test usage at the top of the script.
UScellular was bought by T-Mobile in 2025 and no longer files; the app uses T-Mobile's coverage for it. T-Mobile has no
network of its own in Alaska, so there its coverage is GCI's, which its phones roam on. The workflow's dry run option
builds the files without publishing them.

`5g_sites.json` lists 5G cell sites for the app's mmWave tower alerts, built by `scripts/build_cell_sites.py`
from [OpenCelliD](https://opencellid.org) (crowd-sourced cell positions). No public list says which towers carry
mmWave radios, so the app treats these as "possible" and confirms real mmWave towers with the phone's own radio.
Each cell's position is an average of where phones heard it, so a site can be a few hundred meters off. A carrier's
cells within 150 m are one site, and sites of different carriers within 50 m are one shared tower; sites whose cells all have a short OpenCelliD range (800 m or less, below OpenCelliD's 1,000 m default, from 5+ samples) with 3+ other 5G sites within 1 km are flagged `"m": 1` (more likely mmWave); US Census state outlines split them by state. Built by the
**5G sites** workflow (monthly, and Actions → 5G sites → Run workflow), which needs a free OpenCelliD API token
saved as the repository secret `OPENCELLID_TOKEN`.

**Shared mmWave towers:** phones that confirm mmWave towers report them as issues labelled `mmwave-report`
(tower spots rounded to about 10 m, a random id per phone, no times or routes). The **mmWave reports** workflow
checks and merges them nightly (`scripts/mmwave_master.py`) into `mmwave-towers.json.gz` (about 45 bytes a tower before gzip) in the `mmwave-master` release,
which every phone downloads, and closes each issue with the result. Phone ids stay in `mmwave-state.json`, which only the workflow reads.

`radio_frequencies.json.gz` lists licensed two-way radio transmitters (base stations, repeaters and control stations,
25 to 1000 MHz) with the agency, business or organization that holds each license, the transmitter's spot, its station
class, power and emission type (analog FM, P25, DMR and so on), for the app's nearby frequencies report. Built by
`scripts/build_frequencies.py` from the FCC's Universal Licensing System (the weekly private land mobile file,
`l_LMpriv.zip`, active licenses only) by the **Radio frequencies** workflow (monthly, and Actions → Radio frequencies →
Run workflow); no key needed. Federal agencies (licensed through NTIA, not the FCC) and trunked talkgroups aren't in it.
Try it: download `l_LMpriv.zip` and run `python3 scripts/build_frequencies.py --zip l_LMpriv.zip --states delaware --out /tmp/f`.

`elevation.zip` holds the ground height about every 90 m over the state (one standard `.hgt` file per 1-degree
square), for the app's elevation report on a planned route (total climb and descent, steepest grades, a height chart)
and its estimate of how the hills change the truck's mpg. Built by `scripts/build_elevation.py` from
[Terrain Tiles](https://registry.opendata.aws/terrain-tiles/) (SRTM and USGS 3DEP heights) by the **Elevation**
workflow (Actions → Elevation → Run workflow). The ground doesn't change, so it runs only when started by hand;
map builds keep the file. Try it: `python3 scripts/build_elevation.py --bbox=-81,37,-79,38 --out /tmp/e.zip`.

`public_land_trails.json.gz` lists roads and trails on federal public land with what the managing agency allows there
(trucks, ATVs, or on foot, bike and horse), the season, surface and refuge name. It comes from the layers agencies publish
under the [MAPLand Act](https://www.congress.gov/bill/117th-congress/house-bill/3113); today that's the U.S. Fish and
Wildlife Service's wildlife refuge [roads](https://fws.maps.arcgis.com/home/item.html?id=9277800091c34fb78c706c8733cdd508) and
[trails](https://fws.maps.arcgis.com/home/item.html?id=aa4805f87c0c40e2a0d9d9e2550d577d) (the other agencies are due by April
2027). `scripts/build_trails.py` compares every line with OpenStreetMap so nothing is on the map twice: a road
OpenStreetMap already has keeps OpenStreetMap's line and gets the agency's details, a missing one is added once, and unclear
ones (parallel tracks) are left off and listed in the `trail-review` release. Built by the **Public land trails** workflow
(monthly, and Actions → Public land trails → Run workflow); no key needed. Try the matching: `python3 scripts/test_build_trails.py`.

`public_land.pmtiles` says whose land it is: vector tiles (layer `land`) of the areas agencies, tribes and land trusts hold,
military land, special areas on top of them (wilderness, national monuments) and conservation easements on private land,
from USGS [PAD-US 4.1](https://doi.org/10.5066/P96WBCHS). The app shades the map from it and looks up the zoom 12 tile under
the truck to answer "whose land am I on?" offline. Outer forest and park boundaries are left out because they take in private
land, and easements carry no names because many are the landowner's. Built by `scripts/build_land.py` in the **Public land**
workflow (Actions → Public land → Run workflow), started by hand when USGS puts out a new version, about once a year; map
builds keep the file. The build stops if any sampled shape is missing from the tiles. Test: `python3 scripts/test_build_land.py`.

`flood_zones.pmtiles` holds FEMA's high-risk flood areas: land with at least a 1 in 100 chance of flooding in any year, from the
[National Flood Hazard Layer](https://www.fema.gov/flood-maps/national-flood-hazard-layer) (vector tiles, layer `flood`, zoom 12
only). When a flood warning covers part of a route, the app looks up which stretches lie in these areas, offline. They say where
water goes in a big flood, not whether a road is under water now, and FEMA hasn't mapped every county. Built by
`scripts/build_flood_zones.py` in the **Flood zones** workflow (Actions → Flood zones → Run workflow), started by hand once or
twice a year; map builds keep the file. Test: `python3 scripts/test_build_flood_zones.py`.

`sky_view.bin` says how much of the sky trees and hills block over each road, on a grid of about 100 m squares, for the app's
forecast of where a Starlink dish on the roof will work along a route. A dish lying flat needs the sky above about 35 degrees over
the horizon (Starlink's 110 degree field of view for the Standard and Mini). `scripts/build_sky_view.py` looks out from a point every
40 m of road in 16 directions, over tree heights every ~10 m from Meta and the World Resources Institute
([CHMv2](https://registry.opendata.aws/dataforgood-fb-forestsv2/)) and the pack's own ground heights. Buildings and overpasses aren't
in it. Built by the **Sky view** workflow (Actions → Sky view → Run workflow), started by hand about once a year; map builds keep the
file. No key needed. Test: `python3 scripts/test_build_sky_view.py`.

`speed_limits.bin` holds speed limits for roads where OpenStreetMap has none, and for roads where the state reports another one
(the app then keeps OpenStreetMap's and shows it in grey). OpenStreetMap's own limits are in the routing
tiles; they cover nearly every interstate but only about half of the main highways. The extra ones are the limits the states
report to the Federal Highway Administration with their road inventory (the
[Highway Performance Monitoring System](https://data.transportation.gov/d/42um-tgh5), the same data the crash hotspots use).
`scripts/build_speed_limits.py` lays those road lines over the roads in the state's routing tiles, and first checks them where
OpenStreetMap does have a limit: a class of roads is only used in a state when at least 80% of those miles agree. Limits are
kept by OpenStreetMap way id. Built by the **Speed limits** workflow (Actions → Speed limits → Run workflow), started by hand
about once a year when a new HPMS comes out; map builds keep the file. No key needed. Test: `python3 scripts/test_build_speed_limits.py`.

`business_hours.sqlite` holds the opening hours of named places (gas stations, restaurants, stores, banks and so on) with
each place's time zone. Hours come from OpenStreetMap's `opening_hours` tags and from [All The Places](https://www.alltheplaces.xyz),
which reads the chains' own store pages about weekly. The newest hours win. When nothing says which are newer, a place counts
as open only when both sources say so. All The Places runs from a week with a public holiday are skipped, because chain pages
then show holiday hours. Places with no known hours are listed without any, so the app can say so instead of guessing. Built by
`scripts/build_hours.py` in the **Business hours** workflow (weekly, and Actions → Business hours → Run workflow); no key needed.
Test: `python3 scripts/test_build_hours.py`.
The same file lists the gas stations that sell ethanol-free gasoline (table `ethanol_free`), from OpenStreetMap's
`fuel:ethanol_free` / `fuel:e0` tags and the chains' own pages. The biggest list, Pure-Gas.org, is CC BY-NC
(no commercial use), so it isn't used.
It also lists parking that is free and open to the public (table `free_parking`), from OpenStreetMap's `fee` and `access`
tags. Only parking tagged with both counts, without any that charges at some hours, needs a permit or is set aside for a few
kinds of drivers. Three in four mapped parking areas have neither tag, so one that isn't listed may still be free.

**Work zones (live):** the **Work zones** workflow runs every hour. It reads every feed in USDOT's
[WZDx Feed Registry](https://data.transportation.gov/d/69qe-yiui): the work zone feeds that state DOTs, toll roads
and some cities publish in one shared format. From those it writes `roadwork-<state>.json.gz` (work zones, detours, lane and road
closures, reduced speeds, start and end times) to the `roadwork-live` release, which phones download for their
road work alerts. `roadwork-index.json` there lists each feed's status. It isn't part of the map packs, because it
changes all day. Feeds that need a key you have go in the optional secret `WZDX_FEED_URLS`
(see `.github/workflows/roadwork.yml`). It also reads road closures, crashes and road work from the state 511
sites that share the Iteris 511 platform (Utah, Nevada, Arizona, Alaska, Connecticut, New York, and Idaho,
Wisconsin, Louisiana, Georgia), one free developer key per state, kept in the same secret as `"511-<state>": "KEY"`
(`scripts/roadwork_511.py`). California's lane and road closures come from the Caltrans Lane Closure System files
(12 districts, no key; `scripts/roadwork_caltrans.py`). Maryland, Maine and Louisiana closures (and Louisiana's
crashes) come from those states' public map services (no key; `scripts/roadwork_arcgis.py`). Nebraska's crashes,
closures and road work come from its CARS hub (FEU-g XML; login in secret `CARS_NE_LOGIN` as `username:password`;
`scripts/roadwork_cars.py`). Virginia's crashes and other incidents come from VDOT SmarterRoads' incident
feed (TMDD XML; token in `WZDX_FEED_URLS` as `"vdot-incidents"`, else the `vdot` work zone token is tried;
road closures from its road closures feed with `"vdot-closures"`;
`scripts/roadwork_vdot.py`). Try it: `python3 scripts/build_roadwork.py --out /tmp/rw --geojson scripts/testdata/wzdx-sample.geojson --events511 utah=scripts/testdata/511-sample-v2.json`.

The Road temperatures workflow reads the pavement sensors of about 30 states' road departments twice an hour from October
through April, in one request to the [Iowa Environmental Mesonet](https://mesonet.agron.iastate.edu/api/) (free for any lawful
purpose, commercial included, no key), and writes `road-temps.json.gz` to the `road-temps-live` release for the app's icy
bridge alerts (`scripts/build_road_temps.py`, `.github/workflows/road-temps.yml`). Virginia, West Virginia, North Carolina,
Tennessee, Kentucky, New Jersey, Wisconsin and Texas, among others, have no road temperatures there.

`valhalla_tiles.tar` is the offline routing graph. When every state is built, the workflow builds one
graph for the whole country and cuts it into a piece per state (`scripts/cut_routing.py`), so the
pieces fit together: the app joins the states it has downloaded and gives directions across state lines.
A manifest's `routing_build` names the nationwide graph its piece came from; the app only joins pieces
with the same name. A build of only some states keeps their pieces as they are.

Every state is rebuilt on its own once a month (the 3rd), with fresh OpenStreetMap data.

Built by the **Map packs** workflow (Actions → Map packs → Run workflow, states `all` or
`virginia,north-carolina`). States are listed in `states.json`.

Map data © OpenStreetMap contributors, available under the
[Open Database License](https://opendatacommons.org/licenses/odbl/). Basemap tiles from
[Protomaps](https://protomaps.com). Routing graph built with [Valhalla](https://github.com/valhalla/valhalla).
Fonts: Noto Sans (SIL Open Font License).
Crash data: NHTSA Fatality Analysis Reporting System (public domain, US government work);
Virginia Department of Transportation crash data.
Cell coverage: FCC National Broadband Map (public domain, US government work); carriers' own filings, not drive tests.
Extra speed limits: FHWA Highway Performance Monitoring System (public domain, US government work), as reported by the states; posted signs come first.
Elevation: Terrain Tiles on AWS Open Data (Mapzen), from SRTM and USGS 3DEP (public domain, US government work).
Radio frequencies: FCC Universal Licensing System (public domain, US government work); licensees' own filings.
Business hours: © OpenStreetMap contributors (ODbL) and All The Places (CC0).
Public land: USGS Gap Analysis Project, PAD-US 4.1 (public domain); approximate boundaries, not a legal document.
Tree heights: CHMv2 canopy height map, Meta and World Resources Institute (2026), licensed under CC BY 4.0; source imagery © 2016 Vantor. Turned into blocked-sky shares per road.
Flood zones: FEMA National Flood Hazard Layer (US government work); not an official flood determination.
Public land roads and trails: U.S. Fish and Wildlife Service MAPLand Act layers (US government work; not a legal document, posted signs come first).
5G sites: OpenCelliD (opencellid.org), licensed under CC BY-SA 4.0.
Work zones: the state, toll road and city feeds listed in the USDOT WZDx Feed Registry (public agency data).
Closures and crashes: state DOT 511 sites (UDOT Traffic, NVRoads, AZ511, Alaska 511, CTroads, 511NY and others), developer API.
California closures: Caltrans Lane Closure System via the Commercial Wholesale Web Portal (cwwp2.dot.ca.gov), free data under Caltrans' Conditions of Use.
Maryland, Maine, Louisiana closures: public ArcGIS map services of Maryland SHA, MaineDOT and LaDOTD.

**Aircraft watch list** (release `aircraft-watchlist`, `aircraft-watchlist.json.gz`): government and surveillance
aircraft by ICAO hex address (police, DHS / CBP, FBI and other Justice Department front companies, military, other
government, plus air ambulance / firefighting / survey / TV news aircraft that circle for harmless reasons). Built weekly
by the **Aircraft watch list** workflow from [plane-alert-db](https://github.com/sdr-enthusiasts/plane-alert-db)
(ODbL 1.0) and the FAA aircraft registry (`scripts/build_aircraft.py`). The app matches live ADS-B traffic near the
truck against it.

**High-crime cities** (release `crime-rates`, `crime-cities.json`): cities of 25,000+ people whose violent crime or
vehicle theft rate is at least twice the national rate, from the FBI's yearly city table (Crime Data Explorer, Crime in
the United States Table 8; public domain) and national estimates, plus the worst metro areas for vehicle theft from
NICB's yearly Hot Spots report (hand-kept in `legal/theft-metros.csv`), with US Census outlines. Built by the **Crime
rates** workflow every October 1 (`scripts/build_crime.py`). Citywide yearly rates, not neighborhoods. The app shows
them on the route card, says a heads-up 2 miles before the city line and reminds the driver to lock up when parking.

**Heavy ticketing areas** (release `ticket-areas`, `ticket-areas-<state>.json.gz`): towns and counties whose own police
write at least twice their state's average traffic tickets per mile driven, with US Census outlines. Only states that
publish real counts by police department are covered, so far ten: Virginia ([DCJS Community Policing Act traffic stop
data](https://www.dcjs.virginia.gov/content/community-policing-reports)), New York ([State DMV, Traffic Tickets
Issued](https://data.ny.gov/d/q4hy-kbtf)), Texas ([TCOLE racial profiling
reports](https://www.tcole.texas.gov/content/racial-profiling-reports)), Missouri ([Attorney General, Vehicle Stops
Report](https://ago.mo.gov/get-help/vehicle-stops-report/)), Connecticut ([CTData, traffic
stops](https://www.ctdata.org/connecticut-traffic-stops-data-download/)), California ([DOJ OpenJustice, RIPA stop
data](https://openjustice.doj.ca.gov/data), a year behind the others), Massachusetts ([MassDOT Citation
Portal](https://drivercitationdata.dot.mass.gov/cdp/home)), Maryland ([GOCPP traffic stop
dashboard](https://gocpp.maryland.gov/)), Rhode Island ([UConn IMRP, Traffic Stop
Report](https://imrp.dpp.uconn.edu/publication/), 2022 is the newest) and Illinois ([IDOT, Traffic Stop Study](https://idot.illinois.gov/), 2023, read
from PDFs downloaded by hand with `scripts/read_illinois_report.py`). New York and Massachusetts count tickets, the others
stops that ended in one, so an area is only compared with its own state. Miles driven come from the FHWA's
[HPMS](https://data.transportation.gov/d/42um-tgh5), which has no counts for local streets. State police, campus, park and
airport police aren't counted, and a place needs at least 500 tickets. Built by the **Ticket areas** workflow every February
and November (`scripts/build_ticket_areas.py`, which needs Virginia's and Texas's new addresses once a year, and Rhode Island's
when a new report is out; checks: `python3 scripts/test_build_ticket_areas.py`).

**Border Patrol checkpoints** (release `border-checkpoints`, `border-checkpoints.json`): the fixed checkpoints on highways
in California, Arizona, New Mexico and Texas, with the direction each one stops. No agency publishes a list, so it's kept by
hand in `legal/border-checkpoints.csv`, from [Wikipedia](https://en.wikipedia.org/wiki/United_States_Border_Patrol_interior_checkpoints)
(CC BY-SA) and CBP's station pages, checked against the checkpoint plate readers in the Electronic Frontier Foundation's
[border surveillance data](https://www.eff.org/tl/document/us-mexico-border-surveillance-data) (CC BY 3.0). `scripts/build_checkpoints.py`
puts each on its OpenStreetMap road and warns about mapped ones that aren't listed. Temporary checkpoints, including all of
those near the Canadian border, aren't in it. Built by the **Border checkpoints** workflow when the CSV changes and every three
months (checks: `python3 scripts/test_build_checkpoints.py`).

**Fuel prices** (release `fuel-prices`, `fuel-prices.json`): this week's average pump price per state for regular, midgrade
and premium gasoline and diesel, from the US Energy Information Administration's Gasoline and Diesel Fuel Update (public
domain, no key). EIA only surveys nine states on their own (California only for diesel); the others get their region's
average, and the file names the area each price is for. Built by the **Fuel prices** workflow Monday to Wednesday evenings
(`scripts/build_fuel_prices.py`; checks: `python3 scripts/test_build_fuel_prices.py`). The app uses it for the trip fuel cost
on the route card.

**Hospitals** (release `hospitals`, `hospitals.txt.gz`): whether each hospital registered with Medicare has emergency services, from
Medicare's [Hospital General Information](https://data.cms.gov/provider-data/dataset/xubh-q36u) (public domain, no key), with positions
from the Census Bureau's geocoder. Built by the **Hospitals** workflow every month (checks: `python3 scripts/test_build_hospitals.py`).
The app's "find a hospital" voice command leaves out the ones known to have no emergency room.

**Deer areas** (release `deer-areas`, `deer-<state>.txt.gz`): stretches of road where deer and other animals are hit at least
twice as often as the state's average, both per mile of road and per mile driven. `scripts/build_deer.py` says how, and its
`--check 2018` tests the choice against later crashes. The worst ones are marked, for months with few deer crashes, and each file
says which months are its state's peak and quiet ones. Built every three months by the **Deer areas** workflow. The 19 states
whose records have exact spots, with FHWA's traffic counts:

| States | Source | Years |
|---|---|---|
| AK, CT, FL, GA, ID, IA, KS, MD, MA, SC, TX, WY | [crashes with deer in 23 states](https://doi.org/10.6084/m9.figshare.21112903), collected for a study; never updated | up to 10, ending 2017 to 2021 |
| CO | animals found dead on state highways, Colorado DOT | 2014-2023 |
| MN | crashes with deer, MnDOT, collected by the University of Minnesota | 2013-2022 |
| OR | animals hit on state highways, Oregon DOT | 2015-2019 |
| PA | PennDOT crash records, a new year every summer | 10 newest |
| TN | deer crash map, Department of Safety, kept up to date | 2022 on |
| VA | VDOT crash records, kept up to date | 2017 on |
| WA | deer and elk found dead or in crashes, by the mile of state highway, WSDOT | 2019-2023 |

No license text was found for any of these state records or the study (checked 2026-12-31). A new state needs an entry in `SOURCES`.

**Superfund sites** (release `superfund`, `superfund-<state>.txt.gz`): the sites on the EPA's National Priorities List (final
ones, not proposed or cleaned up and deleted), with simplified outlines and how far from the outline's edge the app should say
something: 1 mile for most, half a mile for sites of 1 to 10 square miles, and a quarter mile for larger ones (military bases,
mining counties, rivers) and for groundwater sites; `scripts/build_superfund.py` says why. From two public EPA layers (CC0, no
key): the list with status information and the [site boundaries](https://catalog.data.gov/dataset/npl-superfund-site-boundaries-epa).
The few sites without an outline count from the EPA's map point. Built by the **Superfund sites** workflow every month (checks:
`python3 scripts/test_build_superfund.py`). The app says a note when parking near one and shows those near the destination on
the route card.

**Oilfield air** (release `oilfield-air`, `oilfield-air-<state>.txt.gz`): where the air may be worse because of oil and gas
sites, as squares of about a third of a mile. A square counts when wells within 1.25 miles produce 100+ barrels a day together
(gas included), a gas flare that burned 10+ million cubic feet last year is within 3 miles, or a gas processing plant is within
1.25 miles; `scripts/build_oilfield.py` says where those distances come from. It's an estimate from where the sites are, not a
measurement. From the [Oil and Gas Infrastructure Mapping database](https://doi.org/10.5281/zenodo.7466757) (OGIM, Environmental
Defense Fund, CC BY 4.0; regrouped into zones). Its state production figures are from 2022. It has no wells for
Virginia, Illinois and Indiana, so those come from the federal HIFLD well list ([copy on
Zenodo](https://doi.org/10.5281/zenodo.19950369), CC BY 4.0) as of 2014 to 2016, with each state's 2024 production from the
Energy Information Administration spread evenly over its wells. Other states without a well list show only flares and gas plants.
Built by the
**Oilfield air** workflow every three months (checks: `python3 scripts/test_build_oilfield.py`). The app shows the stretches on
the route card and says a heads-up 2 miles before each.

**3D map:** the **3D map** workflow fills the `terrain` pre-release: `<state>-terrain.pmtiles`, ground heights as map
tiles made from the state's `elevation.zip` by `terrain/build_terrain_tiles.py` (1 to 200 MB a state), which the app
downloads when 3D is turned on, and MapLibre's unreleased terrain branch compiled for Android (one fixed commit), which
the app repo keeps a copy of. The state map packs don't have these files.

## Signatures

`scripts/upload.sh` puts a small `FILE.sig` beside every file it publishes that the app checks (`scripts/sign_data.py`). A
state's map files have none of their own: the state's signed file list holds their checksums. The app refuses a file whose
signature doesn't fit, and keeps the one it has. Always publish with `scripts/upload.sh`, in a step that has the
`DATA_SIGNING_KEY` secret, or the app won't take the file. A file put on a release by hand has no fitting signature either.

- `DATA_SIGNING_KEY` (repository secret): the private key, made on the owner's own computer with `:core:dataKeys` in the app's repository.
- `scripts/data-public-keys.txt`: the public keys that the app knows, one on each line. Once it's there, a workflow stops
  when the key is missing or is another one.
- **Sign published files** workflow: signs what is already published, without changing it. Run it once when signing starts,
  and with "Replace every signature" after a new key.
- `app-status.json` and `incident-feeds.json` go to the `app-files` release by the **App messages and call lists** workflow
  when they change on main.
- `app-version.json`, in the same release, holds the app's newest build numbers for its "Check for an update" button. The
  **App version** workflow makes it: the app repository starts it after every merge (`main`), and it's run by hand once a
  new version is out on the download page (`direct`) or Google Play (`play`).
