import 'package:material_ui/material_ui.dart';

import '../app_state.dart';
import '../config.dart';
import 'style.dart';

class SettingsScreen extends StatefulWidget {
  const SettingsScreen({super.key, required this.app});

  final AppState app;

  @override
  State<SettingsScreen> createState() => _SettingsScreenState();
}

class _SettingsScreenState extends State<SettingsScreen> {
  late final _key = TextEditingController(text: widget.app.apiKey ?? '');
  bool _obscure = true;

  @override
  void dispose() {
    _key.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final app = widget.app;
    final theme = Theme.of(context);
    return ListenableBuilder(
      listenable: app,
      builder: (context, _) => Scaffold(
        appBar: AppBar(title: const Text('Settings')),
        body: ListView(padding: const EdgeInsets.all(16), children: [
          Text('Live bus times', style: theme.textTheme.titleMedium),
          const SizedBox(height: 4),
          const Text('Live positions come from the government Bus Open Data Service. '
              'Register for a free API key at data.bus-data.dft.gov.uk and paste it here. '
              'It is stored only on this phone.'),
          const SizedBox(height: 12),
          TextField(
            controller: _key,
            obscureText: _obscure,
            autocorrect: false,
            enableSuggestions: false,
            decoration: InputDecoration(
              labelText: 'API key',
              border: const OutlineInputBorder(),
              suffixIcon: IconButton(
                icon: Icon(_obscure ? Icons.visibility : Icons.visibility_off),
                onPressed: () => setState(() => _obscure = !_obscure),
              ),
            ),
          ),
          const SizedBox(height: 8),
          Row(mainAxisAlignment: MainAxisAlignment.end, children: [
            if (app.apiKey != null)
              TextButton(
                onPressed: () {
                  _key.clear();
                  app.setApiKey(null);
                },
                child: const Text('Remove'),
              ),
            const SizedBox(width: 8),
            FilledButton(
              onPressed: () async {
                await app.setApiKey(_key.text);
                if (context.mounted) {
                  ScaffoldMessenger.of(context).showSnackBar(const SnackBar(content: Text('API key saved')));
                }
              },
              child: const Text('Save'),
            ),
          ]),
          const Divider(height: 32),
          Text('Operators', style: theme.textTheme.titleMedium),
          for (final noc in operatorNocs)
            SwitchListTile(
              contentPadding: EdgeInsets.zero,
              secondary: CircleAvatar(radius: 8, backgroundColor: operatorColor(noc)),
              title: Text(operatorName(noc)),
              value: !app.hiddenOperators.contains(noc),
              onChanged: (_) => app.toggleOperator(noc),
            ),
          const Divider(height: 32),
          Text('Timetable', style: theme.textTheme.titleMedium),
          ListTile(
            contentPadding: EdgeInsets.zero,
            title: Text(app.timetableVersion == null ? 'Not downloaded' : 'Built ${app.timetableVersion}'),
            subtitle: app.timetableError == null ? null : Text(app.timetableError!),
            trailing: app.updating
                ? const SizedBox(width: 24, height: 24, child: CircularProgressIndicator(strokeWidth: 2))
                : IconButton(
                    tooltip: 'Check for update',
                    icon: const Icon(Icons.refresh),
                    onPressed: app.updateTimetable,
                  ),
          ),
          const Divider(height: 32),
          Text('Data: Bus Open Data Service and NaPTAN (Open Government Licence v3.0). '
              'Map: © OpenStreetMap contributors. '
              'Not affiliated with First or Stagecoach.',
              style: theme.textTheme.bodySmall),
        ]),
      ),
    );
  }
}
