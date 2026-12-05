import 'package:flutter_riverpod/flutter_riverpod.dart';

import '../api/api_client.dart';
import '../i18n.dart';
import '../models.dart';

/// Overridden in main() with an initialized client (device id + stored refresh token loaded).
final apiProvider = Provider<ApiClient>((ref) => throw UnimplementedError('apiProvider must be overridden'));

final tenantProvider = FutureProvider<TenantConfig>((ref) async {
  final j = await ref.watch(apiProvider).get('/v1/tenant') as Map<String, dynamic>;
  return TenantConfig.fromJson(j);
});

enum AuthState { signedOut, needsConsent, signedIn }

class SessionNotifier extends Notifier<AuthState> {
  @override
  AuthState build() {
    final api = ref.watch(apiProvider);
    api.onSessionExpired = () => state = AuthState.signedOut;
    return api.hasSession ? AuthState.signedIn : AuthState.signedOut;
  }

  Future<void> verify(String phone, String code) async {
    final isNew = await ref.read(apiProvider).verifyOtp(phone, code);
    state = isNew ? AuthState.needsConsent : AuthState.signedIn;
  }

  Future<void> saveConsents({required bool personalization, required bool marketing}) async {
    await ref
        .read(apiProvider)
        .put('/v1/me/consents', body: {'personalization': personalization, 'marketing': marketing});
    state = AuthState.signedIn;
  }

  Future<void> logout() async {
    await ref.read(apiProvider).logout();
    ref.read(branchProvider.notifier).select(null);
    state = AuthState.signedOut;
  }

  Future<void> deleteAccount() async {
    await ref.read(apiProvider).delete('/v1/me');
    await ref.read(apiProvider).forget();
    ref.read(branchProvider.notifier).select(null);
    state = AuthState.signedOut;
  }
}

final sessionProvider = NotifierProvider<SessionNotifier, AuthState>(SessionNotifier.new);

class LocaleNotifier extends Notifier<String> {
  @override
  String build() => 'en';

  void set(String locale) => state = locale;
}

final localeProvider = NotifierProvider<LocaleNotifier, String>(LocaleNotifier.new);
final stringsProvider = Provider<S>((ref) => S(ref.watch(localeProvider)));

class BranchNotifier extends Notifier<Branch?> {
  @override
  Branch? build() => null;

  void select(Branch? b) => state = b;
}

final branchProvider = NotifierProvider<BranchNotifier, Branch?>(BranchNotifier.new);

final branchesProvider = FutureProvider<List<Branch>>((ref) async {
  final rows = await ref.watch(apiProvider).get('/v1/branches') as List<dynamic>;
  return rows.cast<Map<String, dynamic>>().map(Branch.fromJson).toList();
});

/// Result of a browse add: the household allergens the product contains (shown as a warning).
class AddResult {
  const AddResult(this.allergenWarning);

  final List<String> allergenWarning;
}

/// The shopper's active list at the selected branch. Every mutation sends `expected_version`; on a
/// version conflict (family member edited meanwhile) the list reloads and the error is rethrown.
class ActiveListNotifier extends AsyncNotifier<ShoppingList> {
  @override
  Future<ShoppingList> build() async {
    final branch = ref.watch(branchProvider);
    final locale = ref.watch(localeProvider);
    if (branch == null) return ShoppingList.empty;
    final j =
        await ref.read(apiProvider).get('/v1/lists/active', query: {'branch_id': branch.id, 'locale': locale})
            as Map<String, dynamic>;
    return ShoppingList.fromJson(j);
  }

  ApiClient get _api => ref.read(apiProvider);
  String get _locale => ref.read(localeProvider);

  Future<T> _guard<T>(Future<T> Function() op) async {
    try {
      return await op();
    } on ApiException catch (e) {
      if (e.code == 'version_conflict' || e.code == 'list_not_active') ref.invalidateSelf();
      rethrow;
    }
  }

  Future<AddResult> add(String productId, {double quantity = 1}) => _guard(() async {
    final branch = ref.read(branchProvider)!;
    final j = await _api.post(
      '/v1/lists/active/items',
      query: {'locale': _locale},
      body: {'branch_id': branch.id, 'product_id': productId, 'quantity': quantity},
    ) as Map<String, dynamic>;
    state = AsyncData(ShoppingList.fromJson(j['list'] as Map<String, dynamic>));
    return AddResult(((j['allergen_warning'] as List?) ?? const []).map((e) => '$e').toList());
  });

  Future<void> _patch(String productId, Map<String, Object?> body) => _guard(() async {
    final cur = state.requireValue;
    final j = await _api.patch(
      '/v1/lists/${cur.listId}/items/$productId',
      query: {'locale': _locale},
      body: {...body, 'expected_version': cur.version},
    ) as Map<String, dynamic>;
    state = AsyncData(ShoppingList.fromJson(j));
  });

  Future<void> setQuantity(String productId, double q) => _patch(productId, {'quantity': q});

  Future<void> toggle(String productId, bool checked) => _patch(productId, {'checked': checked});

  Future<void> remove(String productId) => _guard(() async {
    final cur = state.requireValue;
    final j = await _api.delete(
      '/v1/lists/${cur.listId}/items/$productId',
      query: {'locale': _locale, 'expected_version': cur.version},
    ) as Map<String, dynamic>;
    state = AsyncData(ShoppingList.fromJson(j));
  });

  void replace(ShoppingList list) => state = AsyncData(list);
}

final activeListProvider = AsyncNotifierProvider<ActiveListNotifier, ShoppingList>(ActiveListNotifier.new);

final ordersProvider = FutureProvider<List<Order>>((ref) async {
  final j = await ref.watch(apiProvider).get('/v1/orders') as Map<String, dynamic>;
  return (j['orders'] as List).cast<Map<String, dynamic>>().map(Order.fromJson).toList();
});

final orderProvider = FutureProvider.family<Order, String>((ref, id) async {
  final j = await ref.watch(apiProvider).get('/v1/orders/$id', query: {'locale': ref.watch(localeProvider)});
  return Order.fromJson(j as Map<String, dynamic>);
});

final householdProvider = FutureProvider<Household>((ref) async {
  final j = await ref.watch(apiProvider).get('/v1/households/me') as Map<String, dynamic>;
  return Household.fromJson(j);
});

final consentsProvider = FutureProvider<Map<String, bool>>((ref) async {
  final j = await ref.watch(apiProvider).get('/v1/me/consents') as Map<String, dynamic>;
  return j.map((k, v) => MapEntry(k, v == true));
});
