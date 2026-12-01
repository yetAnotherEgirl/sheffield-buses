import 'timetable_db.dart';

/// Maps route ids of one timetable build to the ids of the same routes in a
/// newer build. The pipeline numbers routes afresh on every build, so a route
/// is recognised by its operator and number. A few operators publish two
/// routes under the same number (two "X17"s, say); those are told apart by
/// the stops they serve.
///
/// Returns old id -> new id. Routes that are not in the new build are left
/// out.
Map<int, int> matchRoutes(List<RouteKey> from, List<RouteKey> to) {
  (String, String) key(RouteKey r) => (r.noc, r.shortName.trim().toUpperCase());
  final fromGroups = <(String, String), List<RouteKey>>{};
  final toGroups = <(String, String), List<RouteKey>>{};
  for (final r in from) {
    fromGroups.putIfAbsent(key(r), () => []).add(r);
  }
  for (final r in to) {
    toGroups.putIfAbsent(key(r), () => []).add(r);
  }

  final out = <int, int>{};
  for (final MapEntry(key: k, value: olds) in fromGroups.entries) {
    final news = toGroups[k];
    if (news == null) continue;
    if (olds.length == 1 && news.length == 1) {
      out[olds.single.id] = news.single.id;
      continue;
    }
    // Pair the most similar routes first, one to one. Ties go to the lower
    // ids so the result does not depend on query order.
    final pairs = [
      for (final o in olds)
        for (final n in news) (o: o, n: n, score: _similarity(o.atcos, n.atcos)),
    ]..sort((a, b) {
        final c = b.score.compareTo(a.score);
        if (c != 0) return c;
        final c2 = a.o.id.compareTo(b.o.id);
        return c2 != 0 ? c2 : a.n.id.compareTo(b.n.id);
      });
    final usedNew = <int>{};
    for (final p in pairs) {
      if (out.containsKey(p.o.id) || usedNew.contains(p.n.id)) continue;
      out[p.o.id] = p.n.id;
      usedNew.add(p.n.id);
    }
    // More old routes than new ones (two merged into one): the leftovers go
    // to whichever remaining route is most like them.
    for (final p in pairs) {
      out.putIfAbsent(p.o.id, () => p.n.id);
    }
  }
  return out;
}

/// Jaccard similarity of two stop sets.
double _similarity(Set<String> a, Set<String> b) {
  if (a.isEmpty && b.isEmpty) return 0;
  final shared = a.intersection(b).length;
  return shared / (a.length + b.length - shared);
}
