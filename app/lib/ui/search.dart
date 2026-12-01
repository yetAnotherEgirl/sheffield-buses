import 'package:material_ui/material_ui.dart';

import '../app_state.dart';
import '../data/models.dart';
import 'style.dart';

/// A route picked in search, with the [AppState.generation] of the timetable
/// it was read from (a newer one may have been swapped in since).
typedef PickedRoute = ({RouteInfo route, int generation});

/// Searches routes ("52A") and stops ("High Street"). Returns the chosen
/// [Stop] or [PickedRoute], or null if cancelled.
class AppSearch extends SearchDelegate<Object?> {
  AppSearch(this.app) : super(searchFieldLabel: 'Bus number or stop name');

  final AppState app;

  @override
  List<Widget> buildActions(BuildContext context) => [
        if (query.isNotEmpty) IconButton(icon: const Icon(Icons.clear), onPressed: () => query = ''),
      ];

  @override
  Widget buildLeading(BuildContext context) =>
      IconButton(icon: const BackButtonIcon(), onPressed: () => close(context, null));

  @override
  Widget buildResults(BuildContext context) => _results(context);

  @override
  Widget buildSuggestions(BuildContext context) => _results(context);

  Widget _results(BuildContext context) {
    final db = app.db;
    final generation = app.generation;
    final q = query.trim();
    if (q.isEmpty || db == null) {
      return ListView(children: [
        for (final s in app.favouriteStops) _stopTile(context, s, favourite: true),
      ]);
    }
    // Route numbers are short, so search routes from the first character;
    // stop names need at least two.
    final looksLikeRoute = RegExp(r'^[A-Za-z]{0,2}\d').hasMatch(q) || q.length <= 3;
    return FutureBuilder<(List<RouteSummary>, List<Stop>)>(
      future: () async {
        final routes = looksLikeRoute ? await db.searchRoutes(q) : const <RouteSummary>[];
        final stops = q.length >= 2 ? await db.searchStops(q) : const <Stop>[];
        return (
          routes.where((r) => !app.hiddenOperators.contains(r.route.noc)).toList(),
          stops,
        );
      }(),
      builder: (context, snap) {
        final data = snap.data;
        if (data == null) return const LinearProgressIndicator();
        final (routes, stops) = data;
        if (routes.isEmpty && stops.isEmpty) return const ListTile(title: Text('No matching routes or stops'));
        final theme = Theme.of(context);
        Widget header(String t) => Padding(
              padding: const EdgeInsets.fromLTRB(16, 16, 16, 4),
              child: Text(t, style: theme.textTheme.labelLarge?.copyWith(color: theme.colorScheme.primary)),
            );
        return ListView(children: [
          if (routes.isNotEmpty) header('Routes'),
          for (final r in routes)
            ListTile(
              leading: RouteBadge(name: r.route.shortName, noc: r.route.noc),
              title: Text(operatorName(r.route.noc)),
              subtitle: r.headsigns.isEmpty
                  ? null
                  : Text(r.headsigns.join(' ↔ '), maxLines: 1, overflow: TextOverflow.ellipsis),
              onTap: () => close(context, (route: r.route, generation: generation)),
            ),
          if (stops.isNotEmpty) header('Stops'),
          for (final s in stops) _stopTile(context, s),
        ]);
      },
    );
  }

  Widget _stopTile(BuildContext context, Stop s, {bool favourite = false}) => ListTile(
        leading: Icon(favourite ? Icons.star : Icons.directions_bus_outlined),
        title: Text(s.title),
        subtitle: Text([s.locality, if (s.bearing != null) 'towards ${s.bearing}'].whereType<String>().join(' · ')),
        onTap: () => close(context, s),
      );
}
