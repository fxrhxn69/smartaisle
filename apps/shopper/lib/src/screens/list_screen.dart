import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:go_router/go_router.dart';
import 'package:material_ui/material_ui.dart';

import '../models.dart';
import '../state/providers.dart';
import '../widgets/product_widgets.dart';
import 'common.dart';

class ListScreen extends ConsumerStatefulWidget {
  const ListScreen({super.key});

  @override
  ConsumerState<ListScreen> createState() => _ListScreenState();
}

class _ListScreenState extends ConsumerState<ListScreen> {
  bool _inStore = false;

  Future<void> _do(Future<void> Function() op) async {
    final s = ref.read(stringsProvider);
    try {
      await op();
    } on Exception catch (e) {
      if (mounted) showError(context, errorText(e, s));
    }
  }

  @override
  Widget build(BuildContext context) {
    final s = ref.watch(stringsProvider);
    final value = ref.watch(activeListProvider);
    final notifier = ref.read(activeListProvider.notifier);
    final tenant = ref.watch(tenantProvider).value;
    final labels = {for (final a in tenant?.allergens ?? const <Allergen>[]) a.code: a.label(s.locale)};
    return AsyncBody<ShoppingList>(
      value: value,
      onRetry: () => ref.invalidate(activeListProvider),
      builder: (list) {
        if (list.isEmpty) {
          return Center(
            child: Padding(padding: const EdgeInsets.all(24), child: Text(s.t('empty_list'))),
          );
        }
        final items = _inStore ? list.byAisle() : list.items;
        return Column(
          children: [
            SwitchListTile(
              key: const Key('in-store-mode'),
              value: _inStore,
              onChanged: (v) => setState(() => _inStore = v),
              title: Text(s.t('in_store_mode')),
            ),
            Expanded(
              child: RefreshIndicator(
                onRefresh: () => ref.refresh(activeListProvider.future),
                child: ListView.separated(
                  itemCount: items.length,
                  separatorBuilder: (_, _) => const Divider(height: 1),
                  itemBuilder: (context, i) {
                    final it = items[i];
                    final c = it.card;
                    return Dismissible(
                      key: ValueKey(c.productId),
                      direction: DismissDirection.endToStart,
                      background: Container(
                        color: Colors.red.shade100,
                        alignment: Alignment.centerRight,
                        padding: const EdgeInsets.only(right: 16),
                        child: const Icon(Icons.delete),
                      ),
                      onDismissed: (_) => _do(() => notifier.remove(c.productId)),
                      child: CheckboxListTile(
                        controlAffinity: ListTileControlAffinity.leading,
                        value: it.checked,
                        onChanged: (v) => _do(() => notifier.toggle(c.productId, v ?? false)),
                        title: Text(
                          c.displayName,
                          style: it.checked ? const TextStyle(decoration: TextDecoration.lineThrough) : null,
                        ),
                        subtitle: Column(
                          crossAxisAlignment: CrossAxisAlignment.start,
                          children: [
                            Row(
                              children: [
                                StockBadge(c, s),
                                if (c.aisle != null)
                                  Text('  ·  ${s.t('aisle', {'a': c.aisle!})}', style: const TextStyle(fontSize: 12)),
                              ],
                            ),
                            Wrap(children: productTags(c, s)),
                            if (it.reason != null && it.reason!.isNotEmpty)
                              Text(
                                '${s.t('why')} ${it.reason}',
                                style: const TextStyle(fontSize: 11, fontStyle: FontStyle.italic),
                              ),
                            AllergenBanner(it.allergenWarning, s, labels: labels),
                          ],
                        ),
                        secondary: Column(
                          mainAxisSize: MainAxisSize.min,
                          crossAxisAlignment: CrossAxisAlignment.end,
                          children: [
                            Text(s.money(it.lineTotal), style: const TextStyle(fontWeight: FontWeight.w700)),
                            Row(
                              mainAxisSize: MainAxisSize.min,
                              children: [
                                InkWell(
                                  onTap: it.quantity > 1
                                      ? () => _do(() => notifier.setQuantity(c.productId, it.quantity - 1))
                                      : null,
                                  child: const Icon(Icons.remove_circle_outline, size: 20),
                                ),
                                Padding(
                                  padding: const EdgeInsets.symmetric(horizontal: 6),
                                  child: Text(s.qty(it.quantity)),
                                ),
                                InkWell(
                                  onTap: it.quantity < 50
                                      ? () => _do(() => notifier.setQuantity(c.productId, it.quantity + 1))
                                      : null,
                                  child: const Icon(Icons.add_circle_outline, size: 20),
                                ),
                              ],
                            ),
                          ],
                        ),
                      ),
                    );
                  },
                ),
              ),
            ),
            SafeArea(
              top: false,
              child: Padding(
                padding: const EdgeInsets.all(12),
                child: Row(
                  children: [
                    Column(
                      crossAxisAlignment: CrossAxisAlignment.start,
                      mainAxisSize: MainAxisSize.min,
                      children: [
                        Text(
                          '${s.t('estimated_total')}: ${s.money(list.total)}',
                          style: const TextStyle(fontWeight: FontWeight.w700),
                        ),
                        if (list.savings > 0)
                          Text(
                            '${s.t('savings')} ${s.money(list.savings)}',
                            style: TextStyle(color: Colors.teal.shade700),
                          ),
                      ],
                    ),
                    const Spacer(),
                    if (!_inStore)
                      FilledButton(
                        key: const Key('checkout'),
                        onPressed: () => context.push('/checkout'),
                        child: Text(s.t('checkout')),
                      ),
                  ],
                ),
              ),
            ),
          ],
        );
      },
    );
  }
}
