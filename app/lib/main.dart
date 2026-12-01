import 'package:material_ui/material_ui.dart';

import 'app_state.dart';
import 'ui/map_screen.dart';

void main() {
  WidgetsFlutterBinding.ensureInitialized();
  final app = AppState()..init();
  runApp(OpenBusApp(app: app));
}

class OpenBusApp extends StatelessWidget {
  const OpenBusApp({super.key, required this.app});

  final AppState app;

  @override
  Widget build(BuildContext context) {
    const seed = Color(0xFF00695C);
    return MaterialApp(
      title: 'Sheffield Buses',
      debugShowCheckedModeBanner: false,
      theme: ThemeData(colorSchemeSeed: seed, useMaterial3: true),
      darkTheme: ThemeData(colorSchemeSeed: seed, brightness: Brightness.dark, useMaterial3: true),
      home: ListenableBuilder(
        listenable: app,
        builder: (context, _) => switch (app.timetableState) {
          TimetableState.ready => MapScreen(app: app),
          TimetableState.loading => const _Splash(message: 'Downloading timetable…'),
          // A retry (from the button, or on returning to the app) is running.
          TimetableState.missing when app.updating => const _Splash(message: 'Downloading timetable…'),
          TimetableState.missing => _Splash(
              message: app.timetableError ?? 'Could not download the timetable.',
              onRetry: app.updateTimetable,
            ),
        },
      ),
    );
  }
}

class _Splash extends StatelessWidget {
  const _Splash({required this.message, this.onRetry});

  final String message;
  final VoidCallback? onRetry;

  @override
  Widget build(BuildContext context) => Scaffold(
        body: Center(
          child: Padding(
            padding: const EdgeInsets.all(32),
            child: Column(mainAxisSize: MainAxisSize.min, children: [
              const Icon(Icons.directions_bus, size: 64),
              const SizedBox(height: 16),
              Text(message, textAlign: TextAlign.center),
              const SizedBox(height: 16),
              if (onRetry != null)
                FilledButton(onPressed: onRetry, child: const Text('Try again'))
              else if (message.startsWith('Downloading'))
                const CircularProgressIndicator(),
            ]),
          ),
        ),
      );
}
