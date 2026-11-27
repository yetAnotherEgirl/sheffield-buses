import 'package:flutter_map/flutter_map.dart';
import 'package:flutter_map_marker_cluster/flutter_map_marker_cluster.dart';
import 'package:geolocator/geolocator.dart';
import 'package:latlong2/latlong.dart';
import 'package:material_ui/material_ui.dart';

import '../app_state.dart';
import '../config.dart';
import '../data/models.dart';
import '../live/eta.dart';
import 'search.dart';
import 'settings_screen.dart';
import 'stop_sheet.dart';
import 'style.dart';

class MapScreen extends StatefulWidget {
  const MapScreen({super.key, required this.app});

  final AppState app;

  @override
  State<MapScreen> createState() => _MapScreenState();
}

class _MapScreenState extends State<MapScreen> {
  final _map = MapController();
  Stop? _selected;
  List<LiveEstimate> _buses = const [];
  LatLng? _me;

  List<Stop>? _markersFor;
  List<Marker> _stopMarkers = const [];
  Map<Key, Stop> _stopByKey = const {};

  AppState get app => widget.app;

  List<Marker> _markers() {
    // Building thousands of markers is slow, so only rebuild when the stops change.
    if (!identical(_markersFor, app.stops)) {
      _markersFor = app.stops;
      final byKey = <Key, Stop>{};
      final markers = <Marker>[];
      for (final s in app.stops) {
        final key = ValueKey(s.id);
        byKey[key] = s;
        markers.add(Marker(key: key, point: s.point, width: 22, height: 22, child: const _StopDot()));
      }
      _stopMarkers = markers;
      _stopByKey = byKey;
    }
    return _stopMarkers;
  }

  void _select(Stop s, {bool move = true}) {
    setState(() {
      _selected = s;
      _buses = const [];
    });
    if (move) {
      final zoom = _map.camera.zoom < 16 ? 16.5 : _map.camera.zoom;
      // Centre a little above the stop so the sheet doesn't cover it.
      _map.move(s.point, zoom, offset: const Offset(0, -120));
    }
  }

  Future<void> _locate() async {
    final messenger = ScaffoldMessenger.of(context);
    try {
      if (!await Geolocator.isLocationServiceEnabled()) {
        messenger.showSnackBar(const SnackBar(content: Text('Location is turned off')));
        return;
      }
      var perm = await Geolocator.checkPermission();
      if (perm == LocationPermission.denied) perm = await Geolocator.requestPermission();
      if (perm == LocationPermission.denied || perm == LocationPermission.deniedForever) {
        messenger.showSnackBar(const SnackBar(content: Text('Location permission not given')));
        return;
      }
      final pos = await Geolocator.getCurrentPosition(
          locationSettings: const LocationSettings(accuracy: LocationAccuracy.high));
      final me = LatLng(pos.latitude, pos.longitude);
      setState(() => _me = me);
      _map.move(me, 16.5);
    } catch (e) {
      messenger.showSnackBar(SnackBar(content: Text('Could not get your location: $e')));
    }
  }

  Future<void> _search() async {
    final s = await showSearch<Stop?>(context: context, delegate: StopSearch(app));
    if (s != null) _select(s);
  }

  void _favourites() {
    final favs = app.favouriteStops..sort((a, b) => a.title.compareTo(b.title));
    showModalBottomSheet<void>(
      context: context,
      showDragHandle: true,
      builder: (ctx) => favs.isEmpty
          ? const Padding(
              padding: EdgeInsets.fromLTRB(24, 0, 24, 32),
              child: Text('Tap the star on a stop to add it here.'),
            )
          : ListView(shrinkWrap: true, children: [
              for (final s in favs)
                ListTile(
                  leading: const Icon(Icons.star),
                  title: Text(s.title),
                  subtitle: s.locality == null ? null : Text(s.locality!),
                  onTap: () {
                    Navigator.pop(ctx);
                    _select(s);
                  },
                ),
            ]),
    );
  }

  @override
  Widget build(BuildContext context) {
    return ListenableBuilder(
      listenable: app,
      builder: (context, _) {
        final selected = _selected;
        return Scaffold(
          body: Stack(children: [
            FlutterMap(
              mapController: _map,
              options: const MapOptions(
                initialCenter: LatLng(initialLat, initialLon),
                initialZoom: 14,
                minZoom: 10,
                maxZoom: 19,
                interactionOptions: InteractionOptions(flags: InteractiveFlag.all & ~InteractiveFlag.rotate),
              ),
              children: [
                TileLayer(urlTemplate: tileUrl, userAgentPackageName: tileUserAgentPackage, maxNativeZoom: 19),
                MarkerClusterLayerWidget(
                  options: MarkerClusterLayerOptions(
                    markers: _markers(),
                    maxClusterRadius: 50,
                    disableClusteringAtZoom: 16,
                    size: const Size(36, 36),
                    padding: const EdgeInsets.all(60),
                    spiderfyCluster: false,
                    showPolygon: false,
                    onMarkerTap: (m) {
                      final s = _stopByKey[m.key];
                      if (s != null) _select(s, move: false);
                    },
                    builder: (context, markers) => _ClusterBubble(count: markers.length),
                  ),
                ),
                MarkerLayer(markers: [
                  if (selected != null)
                    Marker(point: selected.point, width: 34, height: 34, child: const _SelectedStop()),
                  for (final b in _buses)
                    Marker(
                      point: b.vehicle.position,
                      width: 56,
                      height: 26,
                      child: _BusMarker(
                          name: b.vehicle.lineName ?? '?', noc: b.vehicle.operatorRef ?? ''),
                    ),
                  if (_me != null) Marker(point: _me!, width: 20, height: 20, child: const _MeDot()),
                ]),
                const RichAttributionWidget(
                  alignment: AttributionAlignment.bottomLeft,
                  attributions: [
                    TextSourceAttribution('OpenStreetMap contributors'),
                    TextSourceAttribution('Bus Open Data Service, OGL v3'),
                  ],
                ),
              ],
            ),
            SafeArea(
              child: Padding(
                padding: const EdgeInsets.all(12),
                child: Row(children: [
                  Expanded(
                    child: Material(
                      elevation: 3,
                      borderRadius: BorderRadius.circular(28),
                      child: InkWell(
                        borderRadius: BorderRadius.circular(28),
                        onTap: _search,
                        child: const Padding(
                          padding: EdgeInsets.symmetric(horizontal: 16, vertical: 14),
                          child: Row(children: [
                            Icon(Icons.search),
                            SizedBox(width: 12),
                            Text('Search stops'),
                          ]),
                        ),
                      ),
                    ),
                  ),
                  const SizedBox(width: 8),
                  _RoundButton(icon: Icons.star_outline, tooltip: 'Favourites', onPressed: _favourites),
                  const SizedBox(width: 8),
                  _RoundButton(
                    icon: Icons.settings_outlined,
                    tooltip: 'Settings',
                    onPressed: () => Navigator.push(
                        context, MaterialPageRoute<void>(builder: (_) => SettingsScreen(app: app))),
                  ),
                ]),
              ),
            ),
            if (app.updating)
              const Positioned(top: 0, left: 0, right: 0, child: SafeArea(child: LinearProgressIndicator())),
            if (selected != null && app.db != null)
              StopSheet(
                key: const ValueKey('stop-sheet'),
                app: app,
                stop: selected,
                onClose: () => setState(() {
                  _selected = null;
                  _buses = const [];
                }),
                onLiveVehicles: (v) => setState(() => _buses = v),
              ),
          ]),
          floatingActionButton: selected == null
              ? FloatingActionButton(
                  tooltip: 'My location', onPressed: _locate, child: const Icon(Icons.my_location))
              : null,
        );
      },
    );
  }
}

class _StopDot extends StatelessWidget {
  const _StopDot();

  @override
  Widget build(BuildContext context) => Container(
        decoration: BoxDecoration(
          color: Colors.white,
          shape: BoxShape.circle,
          border: Border.all(color: const Color(0xFF37474F), width: 2),
          boxShadow: const [BoxShadow(blurRadius: 2, color: Colors.black26)],
        ),
        child: const Icon(Icons.directions_bus, size: 12, color: Color(0xFF37474F)),
      );
}

class _SelectedStop extends StatelessWidget {
  const _SelectedStop();

  @override
  Widget build(BuildContext context) => Container(
        decoration: BoxDecoration(
          color: Theme.of(context).colorScheme.primary,
          shape: BoxShape.circle,
          border: Border.all(color: Colors.white, width: 3),
          boxShadow: const [BoxShadow(blurRadius: 4, color: Colors.black38)],
        ),
        child: const Icon(Icons.directions_bus, size: 16, color: Colors.white),
      );
}

class _ClusterBubble extends StatelessWidget {
  const _ClusterBubble({required this.count});
  final int count;

  @override
  Widget build(BuildContext context) => Container(
        decoration: BoxDecoration(
          color: const Color(0xFF37474F).withValues(alpha: 0.85),
          shape: BoxShape.circle,
          border: Border.all(color: Colors.white, width: 2),
        ),
        alignment: Alignment.center,
        child: Text('$count',
            style: const TextStyle(color: Colors.white, fontWeight: FontWeight.bold, fontSize: 12)),
      );
}

class _BusMarker extends StatelessWidget {
  const _BusMarker({required this.name, required this.noc});
  final String name;
  final String noc;

  @override
  Widget build(BuildContext context) => Container(
        padding: const EdgeInsets.symmetric(horizontal: 4),
        decoration: BoxDecoration(
          color: operatorColor(noc),
          borderRadius: BorderRadius.circular(13),
          border: Border.all(color: Colors.white, width: 2),
          boxShadow: const [BoxShadow(blurRadius: 3, color: Colors.black38)],
        ),
        child: FittedBox(
          child: Row(mainAxisSize: MainAxisSize.min, children: [
            const Icon(Icons.directions_bus, size: 14, color: Colors.white),
            const SizedBox(width: 2),
            Text(name, style: const TextStyle(color: Colors.white, fontWeight: FontWeight.bold)),
          ]),
        ),
      );
}

class _MeDot extends StatelessWidget {
  const _MeDot();

  @override
  Widget build(BuildContext context) => Container(
        decoration: BoxDecoration(
          color: Colors.blue,
          shape: BoxShape.circle,
          border: Border.all(color: Colors.white, width: 3),
          boxShadow: const [BoxShadow(blurRadius: 3, color: Colors.black38)],
        ),
      );
}

class _RoundButton extends StatelessWidget {
  const _RoundButton({required this.icon, required this.tooltip, required this.onPressed});
  final IconData icon;
  final String tooltip;
  final VoidCallback onPressed;

  @override
  Widget build(BuildContext context) => Material(
        elevation: 3,
        shape: const CircleBorder(),
        child: IconButton(tooltip: tooltip, icon: Icon(icon), onPressed: onPressed),
      );
}
