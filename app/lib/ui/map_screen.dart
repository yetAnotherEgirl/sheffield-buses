import 'dart:async';

import 'package:flutter_map/flutter_map.dart';
import 'package:flutter_map_marker_cluster/flutter_map_marker_cluster.dart';
import 'package:geolocator/geolocator.dart';
import 'package:latlong2/latlong.dart';
import 'package:material_ui/material_ui.dart';

import '../app_state.dart';
import '../config.dart';
import '../data/models.dart';
import '../live/eta.dart';
import '../live/siri_vm.dart';
import 'route_sheet.dart';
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

  /// The route being shown (from search), with its live buses.
  List<RouteVariant>? _route;
  List<VehiclePosition> _routeBuses = const [];

  /// Routes picked in the stop panel, drawn on the map.
  List<RouteVariant> _highlight = const [];
  int _highlightRequest = 0;
  LatLng? _me;
  double? _meAccuracy;
  StreamSubscription<Position>? _positionSub;
  late final AppLifecycleListener _lifecycle;
  bool _mapReady = false;
  bool _centredOnMe = false;

  /// Only jump to the user's position on launch if they're around Sheffield.
  static bool _nearSheffield(LatLng p) =>
      p.latitude > 53.25 && p.latitude < 53.52 && p.longitude > -1.75 && p.longitude < -1.20;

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
    _highlightRequest++; // drop any highlight still loading for the old stop
    setState(() {
      _selected = s;
      _buses = const [];
      _highlight = const [];
    });
    if (move) {
      final zoom = _map.camera.zoom < 16 ? 16.5 : _map.camera.zoom;
      // Centre a little above the stop so the sheet doesn't cover it.
      _map.move(s.point, zoom, offset: const Offset(0, -120));
    }
  }

  @override
  void initState() {
    super.initState();
    // Stop GPS updates in the background to save battery; resume when back.
    _lifecycle = AppLifecycleListener(
      onHide: _stopTracking,
      onShow: () => _startTracking(ask: false),
    );
    _startTracking(ask: true);
  }

  @override
  void dispose() {
    _lifecycle.dispose();
    _stopTracking();
    super.dispose();
  }

  /// Starts following the user's position. With [ask] the permission prompt
  /// is shown if needed; returns an error message if location can't be used.
  Future<String?> _startTracking({required bool ask}) async {
    if (_positionSub != null) return null;
    try {
      if (!await Geolocator.isLocationServiceEnabled()) return 'Location is turned off';
      var perm = await Geolocator.checkPermission();
      if (perm == LocationPermission.denied && ask) perm = await Geolocator.requestPermission();
      if (perm == LocationPermission.deniedForever) {
        return 'Location permission is blocked. Allow it in Android settings for this app.';
      }
      if (perm == LocationPermission.denied) return 'Location permission not given';
      if (!mounted || _positionSub != null) return null;
      _positionSub = Geolocator.getPositionStream(
        locationSettings: const LocationSettings(accuracy: LocationAccuracy.high, distanceFilter: 5),
      ).listen(_onPosition, onError: (Object e) => debugPrint('location error: $e'));
      return null;
    } catch (e) {
      return 'Could not get your location: $e';
    }
  }

  void _stopTracking() {
    _positionSub?.cancel();
    _positionSub = null;
  }

  void _onPosition(Position pos) {
    if (!mounted) return;
    final me = LatLng(pos.latitude, pos.longitude);
    setState(() {
      _me = me;
      _meAccuracy = pos.accuracy;
    });
    // On launch, start the map on the user (once), unless they've already picked a stop.
    if (!_centredOnMe && _mapReady && _selected == null && _nearSheffield(me)) {
      _map.move(me, 16);
    }
    if (_mapReady) _centredOnMe = true;
  }

  Future<void> _locate() async {
    final messenger = ScaffoldMessenger.of(context);
    final error = await _startTracking(ask: true);
    if (error != null) {
      messenger.showSnackBar(SnackBar(content: Text(error)));
      return;
    }
    final me = _me;
    if (me != null) {
      _map.move(me, _map.camera.zoom < 16 ? 16.5 : _map.camera.zoom);
    } else {
      messenger.showSnackBar(const SnackBar(content: Text('Finding your location…')));
      _centredOnMe = false; // centre on the first fix
    }
  }

  Future<void> _search() async {
    final result = await showSearch<Object?>(context: context, delegate: AppSearch(app));
    if (result is Stop) {
      _select(result);
    } else if (result is RouteInfo) {
      await _showRoute(result);
    }
  }

  Future<void> _showRoute(RouteInfo route) async {
    final db = app.db;
    if (db == null) return;
    final variants = await db.routeVariants(route);
    if (!mounted || variants.isEmpty) return;
    setState(() {
      _route = variants;
      _routeBuses = const [];
      _selected = null;
      _buses = const [];
      _highlight = const [];
    });
    final points = [for (final v in variants) ...v.shape];
    if (points.length > 1) {
      final h = MediaQuery.sizeOf(context).height;
      _map.fitCamera(CameraFit.bounds(
        bounds: LatLngBounds.fromPoints(points),
        // Keep the route clear of the search bar and the panel.
        padding: EdgeInsets.fromLTRB(32, 110, 32, h * 0.4 + 16),
      ));
    }
  }

  /// Draws [routes] on the map. The view stays where it is.
  Future<void> _highlightRoutes(Set<RouteInfo> routes) async {
    final db = app.db;
    final request = ++_highlightRequest;
    if (db == null || routes.isEmpty) {
      setState(() => _highlight = const []);
      return;
    }
    final variants = [for (final r in routes) ...await db.routeVariants(r)];
    if (!mounted || request != _highlightRequest) return; // a newer tap won
    setState(() => _highlight = variants);
  }

  void _closeRoute() => setState(() {
        _route = null;
        _routeBuses = const [];
      });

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
        final route = _route;
        // Lines to draw: the searched-for route plus routes picked at a stop.
        final drawn = [...?route, ..._highlight];
        final drawnStops = <int, (Stop, Color)>{
          for (final v in drawn)
            for (final st in v.stops) st.id: (st, operatorColor(v.route.noc)),
        };
        return Scaffold(
          body: Stack(children: [
            FlutterMap(
              mapController: _map,
              options: MapOptions(
                onMapReady: () {
                  _mapReady = true;
                  final me = _me;
                  if (me != null && !_centredOnMe && _nearSheffield(me)) _map.move(me, 16);
                  _centredOnMe = me != null;
                },
                initialCenter: const LatLng(initialLat, initialLon),
                initialZoom: 14,
                minZoom: 10,
                maxZoom: 19,
                interactionOptions: const InteractionOptions(flags: InteractiveFlag.all & ~InteractiveFlag.rotate),
              ),
              children: [
                TileLayer(urlTemplate: tileUrl, userAgentPackageName: tileUserAgentPackage, maxNativeZoom: 19),
                if (_me != null && (_meAccuracy ?? 0) > 10)
                  CircleLayer(circles: [
                    CircleMarker(
                      point: _me!,
                      radius: _meAccuracy!,
                      useRadiusInMeter: true,
                      color: Colors.blue.withValues(alpha: 0.12),
                      borderColor: Colors.blue.withValues(alpha: 0.4),
                      borderStrokeWidth: 1,
                    ),
                  ]),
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
                if (drawn.isNotEmpty)
                  PolylineLayer(polylines: [
                    for (final v in drawn)
                      Polyline(
                        points: v.shape,
                        strokeWidth: 5,
                        color: operatorColor(v.route.noc).withValues(alpha: 0.85),
                        borderStrokeWidth: 1.5,
                        borderColor: Colors.white,
                      ),
                  ]),
                if (drawnStops.isNotEmpty)
                  _RouteStopsLayer(stops: drawnStops.values.toList(), onTap: (st) => _select(st, move: false)),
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
                  if (selected == null)
                    for (final v in _routeBuses)
                      Marker(
                        point: v.position,
                        width: 56,
                        height: 26,
                        child: _BusMarker(name: v.lineName ?? '?', noc: v.operatorRef ?? ''),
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
                            Text('Search buses or stops'),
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
                onClose: () {
                  _highlightRequest++;
                  setState(() {
                    _selected = null;
                    _buses = const [];
                    _highlight = const [];
                  });
                },
                onLiveVehicles: (v) => setState(() => _buses = v),
                onHighlightRoutes: _highlightRoutes,
              )
            else if (route != null && app.db != null)
              RouteSheet(
                key: const ValueKey('route-sheet'),
                app: app,
                variants: route,
                onClose: _closeRoute,
                onStop: (st) => _select(st),
                onVehicles: (v) => setState(() => _routeBuses = v),
              ),
          ]),
          floatingActionButton: selected == null && route == null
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

/// Stops along the drawn routes. Hidden when zoomed out, where they would
/// overlap into a solid band and hide the route line.
class _RouteStopsLayer extends StatelessWidget {
  const _RouteStopsLayer({required this.stops, required this.onTap});

  final List<(Stop, Color)> stops;
  final ValueChanged<Stop> onTap;

  @override
  Widget build(BuildContext context) {
    if (MapCamera.of(context).zoom < 14.5) return const SizedBox.shrink();
    return MarkerLayer(markers: [
      for (final (st, color) in stops)
        Marker(
          point: st.point,
          width: 14,
          height: 14,
          child: GestureDetector(onTap: () => onTap(st), child: _RouteStopDot(color: color)),
        ),
    ]);
  }
}

class _RouteStopDot extends StatelessWidget {
  const _RouteStopDot({required this.color});
  final Color color;

  @override
  Widget build(BuildContext context) => Container(
        decoration: BoxDecoration(
          color: Colors.white,
          shape: BoxShape.circle,
          border: Border.all(color: color, width: 3),
        ),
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
