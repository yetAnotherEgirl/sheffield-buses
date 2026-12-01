import 'dart:async';

import 'package:material_ui/material_ui.dart';

import '../app_state.dart';
import '../data/models.dart';
import '../live/eta.dart';
import '../live/stop_board.dart';
import 'style.dart';

/// Draggable panel listing a stop's routes and next departures.
class StopSheet extends StatefulWidget {
  const StopSheet({
    super.key,
    required this.app,
    required this.stop,
    required this.onClose,
    required this.onLiveVehicles,
    required this.onHighlightRoutes,
    this.clock,
  });

  final AppState app;
  final Stop stop;
  final VoidCallback onClose;
  final ValueChanged<List<LiveEstimate>> onLiveVehicles;

  /// Called with the routes the user has picked, to draw them on the map.
  final ValueChanged<Set<RouteInfo>> onHighlightRoutes;

  /// For tests: the time the board works from.
  final DateTime Function()? clock;

  @override
  State<StopSheet> createState() => _StopSheetState();
}

class _StopSheetState extends State<StopSheet> {
  late StopBoard _board;

  /// [AppState.generation] of the database [_board] reads from.
  late int _boardGeneration;
  late final AppLifecycleListener _lifecycle;
  Timer? _tick;
  final Set<int> _routeFilter = {};

  @override
  void initState() {
    super.initState();
    _createBoard();
    _lifecycle = AppLifecycleListener(
      onHide: () => _board.pause(),
      onShow: () => _board.resume(),
    );
    // Redraw "x min" labels between live updates.
    _tick = Timer.periodic(const Duration(seconds: 15), (_) => setState(() {}));
  }

  void _createBoard() {
    final app = widget.app;
    _boardGeneration = app.generation;
    // The map hands over stops already resolved in the current timetable;
    // resolving again guards against one read from an older build.
    final stop = app.resolveStop(widget.stop) ?? widget.stop;
    _board = StopBoard(db: app.db!, stop: stop, bods: app.bods, clock: widget.clock)
      ..addListener(_onBoard)
      ..start();
  }

  @override
  void didUpdateWidget(StopSheet old) {
    super.didUpdateWidget(old);
    // widget.app is the same AppState object as old.app, so compare with what
    // the board was actually built from. Stop ids change between timetable
    // builds; the ATCO code does not.
    final app = widget.app;
    final stopChanged = old.stop.atco != widget.stop.atco;
    final dbChanged = !identical(_board.db, app.db);
    if (!stopChanged && !dbChanged && identical(_board.bods, app.bods)) return;
    if (stopChanged) {
      _routeFilter.clear(); // the map clears its highlight when the stop changes
    } else if (dbChanged) {
      // Same stop, new timetable: keep the picked routes, under their new ids.
      final kept = [for (final id in _routeFilter) ?app.resolveRouteId(id, from: _boardGeneration)];
      _routeFilter
        ..clear()
        ..addAll(kept);
    }
    _board.removeListener(_onBoard);
    _board.dispose();
    _createBoard();
  }

  void _onBoard() {
    widget.onLiveVehicles(_board.liveVehicles);
    // After a timetable swap a picked route may no longer call here; drop it
    // rather than filter the list down to nothing.
    if (_board.loaded && _routeFilter.isNotEmpty) {
      final served = {for (final r in _board.routes) r.id};
      if (!served.containsAll(_routeFilter)) {
        _routeFilter.retainWhere(served.contains);
        _emitHighlight();
      }
    }
    setState(() {});
  }

  @override
  void dispose() {
    _tick?.cancel();
    _lifecycle.dispose();
    _board.removeListener(_onBoard);
    _board.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final app = widget.app;
    final hidden = app.hiddenOperators;
    final rows = _board.rows
        .where((r) => !hidden.contains(r.departure.route.noc))
        .where((r) => _routeFilter.isEmpty || _routeFilter.contains(r.departure.route.id))
        .toList();
    final routes = _board.routes.where((r) => !hidden.contains(r.noc)).toList();
    final now = DateTime.now();

    return DraggableScrollableSheet(
      initialChildSize: 0.45,
      minChildSize: 0.2,
      maxChildSize: 0.92,
      snap: true,
      builder: (context, scroll) => Material(
        elevation: 8,
        color: theme.colorScheme.surface,
        borderRadius: const BorderRadius.vertical(top: Radius.circular(16)),
        clipBehavior: Clip.antiAlias,
        child: RefreshIndicator(
          onRefresh: _board.refresh,
          child: CustomScrollView(
            controller: scroll,
            physics: const AlwaysScrollableScrollPhysics(),
            slivers: [
              SliverToBoxAdapter(child: _header(theme)),
              SliverToBoxAdapter(child: _routeChips(routes)),
              SliverToBoxAdapter(child: _status(theme, now)),
              if (!_board.loaded)
                const SliverToBoxAdapter(
                    child: Padding(padding: EdgeInsets.all(24), child: Center(child: CircularProgressIndicator())))
              else if (rows.isEmpty)
                SliverToBoxAdapter(
                  child: Padding(
                    padding: const EdgeInsets.all(24),
                    child: Text('No departures in the next 90 minutes',
                        textAlign: TextAlign.center, style: theme.textTheme.bodyLarge),
                  ),
                )
              else
                SliverList.separated(
                  itemCount: rows.length,
                  separatorBuilder: (_, _) => const Divider(height: 1, indent: 16, endIndent: 16),
                  itemBuilder: (_, i) {
                    final route = rows[i].departure.route;
                    return _DepartureTile(
                      row: rows[i],
                      now: now,
                      onTap: () => _toggleRoute(route, !_routeFilter.contains(route.id)),
                    );
                  },
                ),
              const SliverToBoxAdapter(child: SizedBox(height: 24)),
            ],
          ),
        ),
      ),
    );
  }

  Widget _header(ThemeData theme) {
    final s = widget.stop;
    final fav = widget.app.isFavourite(s);
    return Padding(
      padding: const EdgeInsets.fromLTRB(16, 8, 4, 4),
      child: Column(children: [
        Container(
          width: 36,
          height: 4,
          decoration: BoxDecoration(color: theme.dividerColor, borderRadius: BorderRadius.circular(2)),
        ),
        const SizedBox(height: 8),
        Row(crossAxisAlignment: CrossAxisAlignment.start, children: [
          Expanded(
            child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
              Text(s.title, style: theme.textTheme.titleLarge),
              if (s.locality != null || s.bearing != null)
                Text([s.locality, if (s.bearing != null) 'towards ${s.bearing}'].whereType<String>().join(' · '),
                    style: theme.textTheme.bodyMedium?.copyWith(color: theme.colorScheme.onSurfaceVariant)),
            ]),
          ),
          IconButton(
            tooltip: fav ? 'Remove from favourites' : 'Add to favourites',
            icon: Icon(fav ? Icons.star : Icons.star_border, color: fav ? Colors.amber.shade700 : null),
            onPressed: () => widget.app.toggleFavourite(s).then((_) => setState(() {})),
          ),
          IconButton(tooltip: 'Close', icon: const Icon(Icons.close), onPressed: widget.onClose),
        ]),
      ]),
    );
  }

  Widget _routeChips(List<RouteInfo> routes) {
    if (routes.isEmpty) return const SizedBox.shrink();
    return Padding(
      padding: const EdgeInsets.symmetric(horizontal: 12),
      child: Wrap(
        spacing: 6,
        runSpacing: 6,
        children: [
          for (final r in routes)
            FilterChip(
              label: Text(r.shortName),
              tooltip: '${operatorName(r.noc)} ${r.shortName}',
              selected: _routeFilter.contains(r.id),
              showCheckmark: false,
              side: BorderSide(color: operatorColor(r.noc), width: 1.5),
              // Selected: solid operator colour, so it's obvious which routes are on the map.
              selectedColor: operatorColor(r.noc),
              labelStyle: TextStyle(
                fontWeight: FontWeight.bold,
                color: _routeFilter.contains(r.id) ? Colors.white : operatorColor(r.noc),
              ),
              visualDensity: VisualDensity.compact,
              onSelected: (on) => _toggleRoute(r, on),
            ),
        ],
      ),
    );
  }

  /// Picks or unpicks a route: filters the list and highlights it on the map.
  void _toggleRoute(RouteInfo r, bool on) {
    setState(() => on ? _routeFilter.add(r.id) : _routeFilter.remove(r.id));
    _emitHighlight();
  }

  void _emitHighlight() {
    // The map looks routes up in the current timetable.
    final app = widget.app;
    widget.onHighlightRoutes({
      for (final route in _board.routes)
        if (_routeFilter.contains(route.id)) ?app.resolveRoute(route, from: _boardGeneration),
    });
  }

  Widget _status(ThemeData theme, DateTime now) {
    final style = theme.textTheme.bodySmall?.copyWith(color: theme.colorScheme.onSurfaceVariant);
    final (IconData icon, String text) = switch (_board.liveStatus) {
      LiveStatus.off => (Icons.schedule, 'Timetable only. Add a Bus Open Data key in Settings for live times.'),
      LiveStatus.loading => (Icons.sync, 'Getting live positions…'),
      LiveStatus.error => (Icons.cloud_off, '${_board.liveError ?? 'Live times unavailable'} · showing timetable'),
      LiveStatus.ok => (
          Icons.sensors,
          'Live · updated ${now.difference(_board.lastLiveUpdate!).inSeconds.clamp(0, 999)}s ago'
        ),
    };
    return Padding(
      padding: const EdgeInsets.fromLTRB(16, 10, 16, 4),
      child: Row(children: [
        Icon(icon, size: 16, color: style?.color),
        const SizedBox(width: 6),
        Expanded(child: Text(text, style: style)),
      ]),
    );
  }
}

class _DepartureTile extends StatelessWidget {
  const _DepartureTile({required this.row, required this.now, required this.onTap});

  final BoardRow row;
  final DateTime now;
  final VoidCallback onTap;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final d = row.departure;
    final live = row.live;
    final late = live == null ? 0 : live.delay.inMinutes;
    final chained = live?.matchedBy == MatchKind.previousTrip;
    final sub = live == null
        ? 'Scheduled'
        : chained
            ? late >= 2
                ? 'Bus finishing its last trip · ${formatClock(d.scheduled)}, $late min late'
                : 'Bus finishing its last trip · on time'
            : late >= 2
            ? 'Live · ${formatClock(d.scheduled)}, $late min late'
            : late <= -2
                ? 'Live · ${formatClock(d.scheduled)}, ${-late} min early'
                : 'Live · on time';
    return ListTile(
      onTap: onTap,
      leading: RouteBadge(name: d.route.shortName, noc: d.route.noc),
      title: Text(d.headsign.isEmpty ? operatorName(d.route.noc) : d.headsign,
          maxLines: 1, overflow: TextOverflow.ellipsis),
      subtitle: Text(sub),
      trailing: Row(mainAxisSize: MainAxisSize.min, children: [
        if (live != null) Icon(chained ? Icons.update : Icons.sensors, size: 16, color: theme.colorScheme.primary),
        const SizedBox(width: 4),
        Text(formatWhen(row.time, now),
            style: theme.textTheme.titleMedium?.copyWith(
              fontWeight: FontWeight.bold,
              color: live != null ? theme.colorScheme.primary : null,
            )),
      ]),
    );
  }
}
