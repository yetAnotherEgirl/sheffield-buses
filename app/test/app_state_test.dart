import 'package:flutter_test/flutter_test.dart';
import 'package:open_bus/app_state.dart';
import 'package:open_bus/data/timetable_sync.dart';

class _CountingSync extends TimetableSync {
  int calls = 0;

  @override
  Future<String?> update() async {
    calls++;
    return null; // installed timetable is current
  }
}

void main() {
  test('coming back to the app re-checks the timetable, at most every few hours', () async {
    final sync = _CountingSync();
    final app = AppState(sync: sync);

    app.onResume(); // never checked yet
    await Future<void>.delayed(Duration.zero);
    expect(sync.calls, 1);

    final now = DateTime.now();
    app.onResume(now: now.add(const Duration(minutes: 30)));
    await Future<void>.delayed(Duration.zero);
    expect(sync.calls, 1, reason: 'checked recently');

    app.onResume(now: now.add(AppState.recheckAfter + const Duration(minutes: 1)));
    await Future<void>.delayed(Duration.zero);
    expect(sync.calls, 2);
  });
}
