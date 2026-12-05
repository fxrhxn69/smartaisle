import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:go_router/go_router.dart';
import 'package:material_ui/material_ui.dart';

import 'screens/auth_screens.dart';
import 'screens/checkout_screen.dart';
import 'screens/home_screen.dart';
import 'screens/orders_screen.dart';
import 'state/providers.dart';

/// Pure routing decision (unit-tested): where a user in a given state may be.
String? redirectFor(AuthState auth, bool hasBranch, String location) {
  if (auth == AuthState.signedOut) return location == '/login' ? null : '/login';
  if (auth == AuthState.needsConsent) return location == '/consent' ? null : '/consent';
  if (!hasBranch) return location == '/branch' ? null : '/branch';
  if (location == '/login' || location == '/consent' || location == '/branch') return '/';
  return null;
}

class _RouterRefresh extends ChangeNotifier {
  void ping() => notifyListeners();
}

final routerProvider = Provider<GoRouter>((ref) {
  final refresh = _RouterRefresh();
  ref.listen(sessionProvider, (_, _) => refresh.ping());
  ref.listen(branchProvider, (_, _) => refresh.ping());
  ref.onDispose(refresh.dispose);
  return GoRouter(
    refreshListenable: refresh,
    redirect: (context, state) =>
        redirectFor(ref.read(sessionProvider), ref.read(branchProvider) != null, state.matchedLocation),
    routes: [
      GoRoute(path: '/', builder: (_, _) => const HomeScreen()),
      GoRoute(path: '/login', builder: (_, _) => const LoginScreen()),
      GoRoute(path: '/consent', builder: (_, _) => const ConsentScreen()),
      GoRoute(path: '/branch', builder: (_, _) => const BranchPickerScreen()),
      GoRoute(path: '/checkout', builder: (_, _) => const CheckoutScreen()),
      GoRoute(
        path: '/orders/:id',
        builder: (_, st) => OrderDetailScreen(orderId: st.pathParameters['id']!),
      ),
    ],
  );
});

class ShopperApp extends ConsumerWidget {
  const ShopperApp({super.key});

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    final tenant = ref.watch(tenantProvider).value;
    final locale = ref.watch(localeProvider);
    final seed = Color(tenant?.primaryArgb ?? 0xFF0B7A4B);
    return MaterialApp.router(
      title: tenant?.appName ?? 'SmartAisle',
      debugShowCheckedModeBanner: false,
      theme: ThemeData(colorSchemeSeed: seed, useMaterial3: true),
      locale: Locale(locale),
      supportedLocales: const [Locale('en'), Locale('bn')],
      localizationsDelegates: GlobalMaterialLocalizations.delegates,
      routerConfig: ref.watch(routerProvider),
    );
  }
}
