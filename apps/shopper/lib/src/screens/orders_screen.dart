import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:go_router/go_router.dart';
import 'package:material_ui/material_ui.dart';

import '../i18n.dart';
import '../models.dart';
import '../state/providers.dart';
import 'common.dart';

class OrdersScreen extends ConsumerWidget {
  const OrdersScreen({super.key});

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    final s = ref.watch(stringsProvider);
    return AsyncBody<List<Order>>(
      value: ref.watch(ordersProvider),
      onRetry: () => ref.invalidate(ordersProvider),
      builder: (orders) => orders.isEmpty
          ? Center(child: Text(s.t('no_orders')))
          : RefreshIndicator(
              onRefresh: () => ref.refresh(ordersProvider.future),
              child: ListView(
                children: [
                  for (final o in orders)
                    ListTile(
                      title: Text(o.orderNo),
                      subtitle: Text('${s.t('status_${o.status}')} · ${s.t(o.fulfilment)}'),
                      trailing: Text(s.money(o.total)),
                      leading: Icon(
                        o.status == 'awaiting_substitution' ? Icons.notification_important : Icons.receipt_long,
                        color: o.status == 'awaiting_substitution' ? Colors.orange : null,
                      ),
                      onTap: () => context.push('/orders/${o.id}'),
                    ),
                ],
              ),
            ),
    );
  }
}

class OrderDetailScreen extends ConsumerWidget {
  const OrderDetailScreen({super.key, required this.orderId});

  final String orderId;

  Future<void> _act(BuildContext context, WidgetRef ref, Future<void> Function() op, {String? done}) async {
    final s = ref.read(stringsProvider);
    try {
      await op();
      ref.invalidate(orderProvider(orderId));
      ref.invalidate(ordersProvider);
      if (done != null && context.mounted) showInfo(context, s.t(done));
    } on Exception catch (e) {
      if (context.mounted) showError(context, errorText(e, s));
      ref.invalidate(orderProvider(orderId));
    }
  }

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    final s = ref.watch(stringsProvider);
    final api = ref.read(apiProvider);
    return Scaffold(
      appBar: AppBar(title: Text(s.t('orders'))),
      body: AsyncBody<Order>(
        value: ref.watch(orderProvider(orderId)),
        onRetry: () => ref.invalidate(orderProvider(orderId)),
        builder: (o) => RefreshIndicator(
          onRefresh: () => ref.refresh(orderProvider(orderId).future),
          child: ListView(
            padding: const EdgeInsets.all(16),
            children: [
              Text(o.orderNo, style: Theme.of(context).textTheme.titleLarge),
              Text('${s.t('status_${o.status}')} · ${s.t(o.fulfilment)}${o.branch != null ? ' · ${o.branch}' : ''}'),
              if (o.slotStart != null && o.slotEnd != null) Text(s.slot(o.slotStart!, o.slotEnd!)),
              if (o.requiresAgeCheck) Text(s.t('age_check_note'), style: const TextStyle(fontSize: 12)),
              for (final sub in o.pendingSubstitutions)
                Card(
                  key: Key('sub-${sub.id}'),
                  color: Colors.orange.shade50,
                  child: Padding(
                    padding: const EdgeInsets.all(12),
                    child: Column(
                      crossAxisAlignment: CrossAxisAlignment.start,
                      children: [
                        Text(s.t('substitution_request'), style: const TextStyle(fontWeight: FontWeight.w700)),
                        Text(
                          '${o.items.where((i) => i.itemId == sub.itemId).map((i) => i.name).firstOrNull ?? ''} → '
                          '${s.qty(sub.quantity)} × ${sub.name}',
                        ),
                        Text(sub.reason, style: const TextStyle(fontSize: 12)),
                        Text(
                          s.t('price_diff', {'m': '${sub.priceDiff >= 0 ? '+' : '−'}${s.money(sub.priceDiff.abs())}'}),
                        ),
                        Text(
                          s.t('expires_at', {'t': TimeOfDay.fromDateTime(sub.expiresAt.toLocal()).format(context)}),
                          style: const TextStyle(fontSize: 12),
                        ),
                        Row(
                          mainAxisAlignment: MainAxisAlignment.end,
                          children: [
                            TextButton(
                              onPressed: () => _act(
                                context,
                                ref,
                                () => api.post(
                                  '/v1/orders/$orderId/substitutions/${sub.id}/decision',
                                  body: {'approve': false},
                                ),
                              ),
                              child: Text(s.t('reject')),
                            ),
                            FilledButton(
                              onPressed: () => _act(
                                context,
                                ref,
                                () => api.post(
                                  '/v1/orders/$orderId/substitutions/${sub.id}/decision',
                                  body: {'approve': true},
                                ),
                              ),
                              child: Text(s.t('approve')),
                            ),
                          ],
                        ),
                      ],
                    ),
                  ),
                ),
              const Divider(),
              for (final i in o.items)
                ListTile(
                  dense: true,
                  contentPadding: EdgeInsets.zero,
                  title: Text(
                    '${s.qty(i.quantity)} × ${i.name}',
                    style: i.status == 'unavailable' ? const TextStyle(decoration: TextDecoration.lineThrough) : null,
                  ),
                  subtitle: i.status == 'pending' ? null : Text(i.status),
                  trailing: Text(s.money(i.lineTotal)),
                ),
              for (final sub in o.substitutions.where((x) => x.status == 'approved'))
                ListTile(
                  dense: true,
                  contentPadding: EdgeInsets.zero,
                  leading: const Icon(Icons.swap_horiz, size: 18),
                  title: Text('${s.qty(sub.quantity)} × ${sub.name}'),
                ),
              const Divider(),
              _row(s.t('subtotal'), s.money(o.subtotal)),
              if (o.savings > 0) _row(s.t('savings'), s.money(o.savings)),
              if (o.deliveryFee > 0) _row(s.t('delivery_fee'), s.money(o.deliveryFee)),
              _row(s.t('total'), s.money(o.total), bold: true),
              if (o.paymentMethod != null) Text(s.t(o.paymentMethod!), style: const TextStyle(fontSize: 12)),
              const SizedBox(height: 16),
              Row(
                children: [
                  if (o.cancellable)
                    OutlinedButton(
                      onPressed: () async {
                        final ok = await confirm(context, s.t('cancel_order'), s);
                        if (ok && context.mounted) _act(context, ref, () => api.post('/v1/orders/$orderId/cancel'));
                      },
                      child: Text(s.t('cancel_order')),
                    ),
                  const Spacer(),
                  FilledButton.icon(
                    key: const Key('reorder'),
                    onPressed: () => _act(context, ref, () async {
                      final j = await api.post(
                        '/v1/orders/$orderId/reorder',
                        query: {'locale': s.locale},
                      ) as Map<String, dynamic>;
                      ref
                          .read(activeListProvider.notifier)
                          .replace(ShoppingList.fromJson(j['list'] as Map<String, dynamic>));
                    }, done: 'reordered'),
                    icon: const Icon(Icons.replay),
                    label: Text(s.t('reorder')),
                  ),
                ],
              ),
            ],
          ),
        ),
      ),
    );
  }

  Widget _row(String a, String b, {bool bold = false}) {
    final style = bold ? const TextStyle(fontWeight: FontWeight.w700) : null;
    return Row(
      children: [
        Text(a, style: style),
        const Spacer(),
        Text(b, style: style),
      ],
    );
  }
}

Future<bool> confirm(BuildContext context, String message, S s) async =>
    await showDialog<bool>(
      context: context,
      builder: (c) => AlertDialog(
        content: Text(message),
        actions: [
          TextButton(onPressed: () => Navigator.pop(c, false), child: Text(s.t('cancel'))),
          FilledButton(onPressed: () => Navigator.pop(c, true), child: Text(s.t('confirm'))),
        ],
      ),
    ) ??
    false;
