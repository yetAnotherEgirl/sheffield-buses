import 'package:intl/intl.dart';
import 'package:material_ui/material_ui.dart';

/// Colours used to tell the operators apart. Plain colours, not brand marks.
Color operatorColor(String noc) => switch (noc) {
      'FSYO' => const Color(0xFF6A1B9A),
      'SYRK' => const Color(0xFF1565C0),
      _ => Colors.blueGrey,
    };

String operatorName(String noc) => switch (noc) {
      'FSYO' => 'First',
      'SYRK' => 'Stagecoach',
      _ => noc,
    };

final _hm = DateFormat.Hm();

/// "Due", "4 min" (under 20 minutes away), otherwise "14:32".
String formatWhen(DateTime t, DateTime now) {
  final mins = t.difference(now).inSeconds / 60;
  if (mins < 1) return 'Due';
  if (mins < 20) return '${mins.floor()} min';
  return _hm.format(t);
}

String formatClock(DateTime t) => _hm.format(t);

class RouteBadge extends StatelessWidget {
  const RouteBadge({super.key, required this.name, required this.noc, this.dense = false});

  final String name;
  final String noc;
  final bool dense;

  @override
  Widget build(BuildContext context) {
    return Container(
      constraints: BoxConstraints(minWidth: dense ? 36 : 46),
      padding: EdgeInsets.symmetric(horizontal: 6, vertical: dense ? 2 : 4),
      decoration: BoxDecoration(color: operatorColor(noc), borderRadius: BorderRadius.circular(6)),
      child: Text(name,
          textAlign: TextAlign.center,
          style: TextStyle(color: Colors.white, fontWeight: FontWeight.bold, fontSize: dense ? 13 : 15)),
    );
  }
}
