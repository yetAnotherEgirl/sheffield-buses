import 'package:fake_async/fake_async.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:open_bus/app_state.dart';

import 'support/timetable_fixture.dart';

void main() {
  test('coming back to the app re-checks the timetable, at most every few hours', () async {
    final sync = FakeSync([]);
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
    app.dispose();
  });

  test('after a failed check (no signal) the next resume retries soon, backing off', () async {
    var now = DateTime(2026, 12, 1, 8);
    final sync = FakeSync([])..failWith = Exception('Failed host lookup');
    final app = AppState(sync: sync, clock: () => now);

    Future<void> resumeAt(Duration after) async {
      app.onResume(now: now = DateTime(2026, 12, 1, 8).add(after));
      await Future<void>.delayed(Duration.zero);
    }

    await resumeAt(Duration.zero);
    expect(sync.calls, 1);

    // Retries after 2, then 4, then 8 minutes; not on every resume.
    await resumeAt(const Duration(minutes: 1));
    expect(sync.calls, 1, reason: 'not hammering the server');
    await resumeAt(const Duration(minutes: 2));
    expect(sync.calls, 2, reason: 'retried well before ${AppState.recheckAfter}');
    await resumeAt(const Duration(minutes: 5));
    expect(sync.calls, 2);
    await resumeAt(const Duration(minutes: 6));
    expect(sync.calls, 3);
    await resumeAt(const Duration(minutes: 13));
    expect(sync.calls, 3);
    await resumeAt(const Duration(minutes: 14));
    expect(sync.calls, 4);

    // Back online: success, then the normal interval again.
    sync.failWith = null;
    await resumeAt(const Duration(minutes: 30));
    expect(sync.calls, 5);
    await resumeAt(const Duration(minutes: 31));
    expect(sync.calls, 5);
    await resumeAt(const Duration(minutes: 30) + AppState.recheckAfter);
    expect(sync.calls, 6);
    app.dispose();
  });

  test('the retry delay doubles and is capped at the normal interval', () {
    expect(AppState.retryDelay(1), AppState.retryAfterFailure);
    expect(AppState.retryDelay(2), AppState.retryAfterFailure * 2);
    expect(AppState.retryDelay(3), AppState.retryAfterFailure * 4);
    expect(AppState.retryDelay(20), AppState.recheckAfter);
    expect(AppState.retryDelay(1000), AppState.recheckAfter);
  });

  test('with no timetable yet, a failed check is shown (there is nothing else to show)', () async {
    final sync = FakeSync([])..failWith = Exception('Failed host lookup');
    final app = AppState(sync: sync);
    await app.updateTimetable(background: true);
    expect(app.timetableState, TimetableState.missing);
    expect(app.timetableError, contains('Failed host lookup'));
    app.dispose();
  });

  test('while the app stays open after a failed check, it retries when the backoff runs out', () {
    fakeAsync((async) {
      final start = DateTime(2026, 12, 1, 8);
      final sync = FakeSync([])..failWith = Exception('Failed host lookup');
      final app = AppState(sync: sync, clock: () => start.add(async.elapsed));
      app.onResume();
      async.flushMicrotasks();
      expect(sync.calls, 1);

      async.elapse(const Duration(minutes: 1, seconds: 59));
      expect(sync.calls, 1);
      async.elapse(const Duration(seconds: 1));
      expect(sync.calls, 2, reason: 'retried after 2 minutes without a resume');
      async.elapse(const Duration(minutes: 4));
      expect(sync.calls, 3, reason: 'then after 4');

      sync.failWith = null;
      async.elapse(const Duration(minutes: 8));
      expect(sync.calls, 4);
      async.elapse(const Duration(hours: 10));
      expect(sync.calls, 4, reason: 'no more timed checks once one has worked');
      app.dispose();
    });
  });

  test('no timed retries while the app is in the background', () {
    fakeAsync((async) {
      final sync = FakeSync([])..failWith = Exception('Failed host lookup');
      final app = AppState(sync: sync, clock: () => DateTime(2026, 12, 1).add(async.elapsed));
      app.onResume();
      async.flushMicrotasks();
      app.onHide();
      async.elapse(const Duration(hours: 5));
      expect(sync.calls, 1);
      app.onResume(); // back: the check is due, so it runs at once
      async.flushMicrotasks();
      expect(sync.calls, 2);
      app.dispose();
    });
  });
}
