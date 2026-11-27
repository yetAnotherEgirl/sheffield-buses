import 'package:material_ui/material_ui.dart';

import '../app_state.dart';
import '../data/models.dart';

class StopSearch extends SearchDelegate<Stop?> {
  StopSearch(this.app) : super(searchFieldLabel: 'Stop name or area');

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
    if (query.trim().length < 2 || db == null) {
      final favs = app.favouriteStops;
      return ListView(children: [
        for (final s in favs) _tile(context, s, favourite: true),
      ]);
    }
    return FutureBuilder<List<Stop>>(
      future: db.searchStops(query),
      builder: (context, snap) {
        final stops = snap.data;
        if (stops == null) return const LinearProgressIndicator();
        if (stops.isEmpty) return const ListTile(title: Text('No matching stops'));
        return ListView(children: [for (final s in stops) _tile(context, s)]);
      },
    );
  }

  Widget _tile(BuildContext context, Stop s, {bool favourite = false}) => ListTile(
        leading: Icon(favourite ? Icons.star : Icons.directions_bus_outlined),
        title: Text(s.title),
        subtitle: Text([s.locality, if (s.bearing != null) 'towards ${s.bearing}'].whereType<String>().join(' · ')),
        onTap: () => close(context, s),
      );
}
