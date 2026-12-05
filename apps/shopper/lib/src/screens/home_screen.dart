import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:material_ui/material_ui.dart';

import '../state/providers.dart';
import 'assistant_screen.dart';
import 'browse_screen.dart';
import 'list_screen.dart';
import 'orders_screen.dart';
import 'profile_screen.dart';

class HomeScreen extends ConsumerStatefulWidget {
  const HomeScreen({super.key});

  @override
  ConsumerState<HomeScreen> createState() => _HomeScreenState();
}

class _HomeScreenState extends ConsumerState<HomeScreen> {
  int _tab = 0;

  @override
  Widget build(BuildContext context) {
    final s = ref.watch(stringsProvider);
    final tenant = ref.watch(tenantProvider).value;
    final branch = ref.watch(branchProvider);
    final count = ref.watch(activeListProvider).value?.items.length ?? 0;
    const tabs = [AssistantScreen(), BrowseScreen(), ListScreen(), OrdersScreen(), ProfileScreen()];
    return Scaffold(
      appBar: AppBar(
        title: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Text(tenant?.appName ?? ''),
            if (branch != null) Text(branch.name, style: Theme.of(context).textTheme.bodySmall),
          ],
        ),
      ),
      body: IndexedStack(index: _tab, children: tabs),
      bottomNavigationBar: NavigationBar(
        selectedIndex: _tab,
        onDestinationSelected: (i) {
          setState(() => _tab = i);
          if (i == 3) ref.invalidate(ordersProvider);
        },
        destinations: [
          NavigationDestination(icon: const Icon(Icons.auto_awesome), label: s.t('assistant')),
          NavigationDestination(icon: const Icon(Icons.search), label: s.t('browse')),
          NavigationDestination(
            icon: Badge(isLabelVisible: count > 0, label: Text('$count'), child: const Icon(Icons.checklist)),
            label: s.t('list'),
          ),
          NavigationDestination(icon: const Icon(Icons.receipt_long), label: s.t('orders')),
          NavigationDestination(icon: const Icon(Icons.person), label: s.t('profile')),
        ],
      ),
    );
  }
}
