import 'package:material_ui/material_ui.dart';

import '../app_state.dart';
import '../data/models.dart';
import '../live/route_live.dart';
import '../live/siri_vm.dart';
import '../live/stop_board.dart' show LiveStatus;
import 'style.dart';

/// Panel for one route: its stops in order (per direction) and how many of
/// its buses are live right now.
class RouteSheet extends StatefulWidget {
  const RouteSheet({
    super.key,
    required this.app,
    required this.variants,
    required this.onClose,
    required this.onStop,
    required this.onVehicles,
  });

  final AppState app;
  final List<RouteVariant> variants;
  final VoidCallback onClose;
  final ValueChanged<Stop> onStop;
  final ValueChanged<List<VehiclePosition>> onVehicles;

  @override
  State<RouteSheet> createState() => _RouteSheetState();
}

class _RouteSheetState extends State<RouteSheet> {
  late RouteLive _live;
  late final AppLifecycleListener _lifecycle;
  int _dir = 0;

  RouteInfo get route => widget.variants.first.route;

  @override
  void initState() {
    super.initState();
    _create();
    _lifecycle = AppLifecycleListener(onHide: () => _live.pause(), onShow: () => _live.resume());
  }

  void _create() {
    _live = RouteLive(route: route, variants: widget.variants, bods: widget.app.bods)
      ..addListener(_onLive)
      ..start();
  }

  @override
  void didUpdateWidget(RouteSheet old) {
    super.didUpdateWidget(old);
    // widget.app is the same AppState object as old.app, so compare with what
    // the live tracker was built from. After a timetable swap the map hands
    // over the same route re-read from the new database (route ids change
    // between builds, so compare by operator and number).
    if (identical(old.variants, widget.variants) && identical(_live.bods, widget.app.bods)) return;
    final before = old.variants.first.route;
    final sameRoute = before.noc == route.noc && before.shortName == route.shortName;
    if (!sameRoute) {
      _dir = 0;
    } else if (!identical(old.variants, widget.variants)) {
      // Stay on the direction being shown; the order of directions can change.
      final shown = old.variants[_dir.clamp(0, old.variants.length - 1)].direction;
      final i = widget.variants.indexWhere((v) => v.direction == shown);
      _dir = i < 0 ? 0 : i;
    }
    _live
      ..removeListener(_onLive)
      ..dispose();
    _create();
  }

  void _onLive() {
    widget.onVehicles(_live.vehicles);
    setState(() {});
  }

  @override
  void dispose() {
    _lifecycle.dispose();
    _live
      ..removeListener(_onLive)
      ..dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final variants = widget.variants;
    final v = variants[_dir.clamp(0, variants.length - 1)];
    final color = operatorColor(route.noc);

    return DraggableScrollableSheet(
      initialChildSize: 0.4,
      minChildSize: 0.2,
      maxChildSize: 0.92,
      snap: true,
      builder: (context, scroll) => Material(
        elevation: 8,
        color: theme.colorScheme.surface,
        borderRadius: const BorderRadius.vertical(top: Radius.circular(16)),
        clipBehavior: Clip.antiAlias,
        child: CustomScrollView(controller: scroll, slivers: [
          SliverToBoxAdapter(
            child: Padding(
              padding: const EdgeInsets.fromLTRB(16, 8, 4, 0),
              child: Column(children: [
                Container(
                  width: 36,
                  height: 4,
                  decoration: BoxDecoration(color: theme.dividerColor, borderRadius: BorderRadius.circular(2)),
                ),
                const SizedBox(height: 8),
                Row(children: [
                  RouteBadge(name: route.shortName, noc: route.noc),
                  const SizedBox(width: 12),
                  Expanded(child: Text(operatorName(route.noc), style: theme.textTheme.titleLarge)),
                  IconButton(tooltip: 'Close', icon: const Icon(Icons.close), onPressed: widget.onClose),
                ]),
              ]),
            ),
          ),
          if (variants.length > 1)
            SliverToBoxAdapter(
              child: Padding(
                padding: const EdgeInsets.fromLTRB(12, 8, 12, 0),
                child: SegmentedButton<int>(
                  showSelectedIcon: false,
                  segments: [
                    for (var i = 0; i < variants.length; i++)
                      ButtonSegment(
                        value: i,
                        label: Text('To ${variants[i].headsign}', maxLines: 1, overflow: TextOverflow.ellipsis),
                      ),
                  ],
                  selected: {_dir},
                  onSelectionChanged: (s) => setState(() => _dir = s.first),
                ),
              ),
            )
          else
            SliverToBoxAdapter(
              child: Padding(
                padding: const EdgeInsets.fromLTRB(16, 4, 16, 0),
                child: Text('To ${v.headsign}', style: theme.textTheme.titleMedium),
              ),
            ),
          SliverToBoxAdapter(child: _status(theme)),
          SliverList.builder(
            itemCount: v.stops.length,
            itemBuilder: (_, i) => _StopRow(
              stop: v.stops[i],
              color: color,
              first: i == 0,
              last: i == v.stops.length - 1,
              onTap: () => widget.onStop(v.stops[i]),
            ),
          ),
          const SliverToBoxAdapter(child: SizedBox(height: 24)),
        ]),
      ),
    );
  }

  Widget _status(ThemeData theme) {
    final style = theme.textTheme.bodySmall?.copyWith(color: theme.colorScheme.onSurfaceVariant);
    final n = _live.vehicles.length;
    final (IconData icon, String text) = switch (_live.status) {
      LiveStatus.off => (Icons.schedule, 'Add a Bus Open Data key in Settings to see these buses live.'),
      LiveStatus.loading => (Icons.sync, 'Finding buses…'),
      LiveStatus.error => (Icons.cloud_off, _live.error ?? 'Live positions unavailable'),
      LiveStatus.ok => (Icons.sensors, n == 0 ? 'No buses on this route right now' : '$n ${n == 1 ? 'bus' : 'buses'} live on the map'),
    };
    return Padding(
      padding: const EdgeInsets.fromLTRB(16, 10, 16, 6),
      child: Row(children: [
        Icon(icon, size: 16, color: style?.color),
        const SizedBox(width: 6),
        Expanded(child: Text(text, style: style)),
      ]),
    );
  }
}

/// A stop in the route list, drawn on a vertical line like a route diagram.
class _StopRow extends StatelessWidget {
  const _StopRow({
    required this.stop,
    required this.color,
    required this.first,
    required this.last,
    required this.onTap,
  });

  final Stop stop;
  final Color color;
  final bool first;
  final bool last;
  final VoidCallback onTap;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final end = first || last;
    return InkWell(
      onTap: onTap,
      child: IntrinsicHeight(
        child: Row(children: [
          const SizedBox(width: 28),
          SizedBox(
            width: 20,
            child: Stack(alignment: Alignment.center, children: [
              Column(children: [
                Expanded(child: Container(width: 4, color: first ? Colors.transparent : color)),
                Expanded(child: Container(width: 4, color: last ? Colors.transparent : color)),
              ]),
              Container(
                width: end ? 16 : 12,
                height: end ? 16 : 12,
                decoration: BoxDecoration(
                  color: end ? color : theme.colorScheme.surface,
                  shape: BoxShape.circle,
                  border: Border.all(color: color, width: 3),
                ),
              ),
            ]),
          ),
          const SizedBox(width: 14),
          Expanded(
            child: Padding(
              padding: const EdgeInsets.symmetric(vertical: 10),
              child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
                Text(stop.title,
                    style: end ? theme.textTheme.bodyLarge?.copyWith(fontWeight: FontWeight.bold) : theme.textTheme.bodyLarge),
                if (stop.locality != null)
                  Text(stop.locality!,
                      style: theme.textTheme.bodySmall?.copyWith(color: theme.colorScheme.onSurfaceVariant)),
              ]),
            ),
          ),
          const Icon(Icons.chevron_right),
          const SizedBox(width: 8),
        ]),
      ),
    );
  }
}
