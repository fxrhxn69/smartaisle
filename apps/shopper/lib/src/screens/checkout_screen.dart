import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:go_router/go_router.dart';
import 'package:material_ui/material_ui.dart';
import 'package:uuid/uuid.dart';

import '../api/api_client.dart';
import '../models.dart';
import '../state/providers.dart';
import 'common.dart';

class CheckoutScreen extends ConsumerStatefulWidget {
  const CheckoutScreen({super.key});

  @override
  ConsumerState<CheckoutScreen> createState() => _CheckoutScreenState();
}

class _CheckoutScreenState extends ConsumerState<CheckoutScreen> {
  String _fulfilment = 'pickup';
  String _subPolicy = 'ask_me';
  String _payment = 'pay_at_counter';
  String? _slotId;
  List<Slot>? _slots;
  bool _busy = false;
  final _address = TextEditingController();

  /// One key per checkout attempt: a retried tap (or network retry) can never create a second order.
  final String _idempotencyKey = const Uuid().v4().replaceAll('-', '');

  @override
  void initState() {
    super.initState();
    _loadSlots();
  }

  @override
  void dispose() {
    _address.dispose();
    super.dispose();
  }

  Future<void> _loadSlots() async {
    setState(() {
      _slots = null;
      _slotId = null;
    });
    final branch = ref.read(branchProvider)!;
    try {
      final j =
          await ref.read(apiProvider).get('/v1/fulfilment/slots', query: {'branch_id': branch.id, 'kind': _fulfilment})
              as Map<String, dynamic>;
      final slots = (j['slots'] as List).cast<Map<String, dynamic>>().map(Slot.fromJson).toList();
      if (mounted) setState(() => _slots = slots);
    } on Exception {
      if (mounted) setState(() => _slots = const []);
    }
  }

  Future<void> _place(ShoppingList list) async {
    final s = ref.read(stringsProvider);
    setState(() => _busy = true);
    try {
      final j =
          await ref
                  .read(apiProvider)
                  .post(
                    '/v1/orders',
                    query: {'locale': s.locale},
                    headers: {'Idempotency-Key': _idempotencyKey},
                    body: {
                      'list_id': list.listId,
                      'fulfilment': _fulfilment,
                      'slot_id': _slotId,
                      'payment_method': _payment,
                      'sub_policy': _subPolicy,
                      if (_fulfilment == 'delivery') 'delivery_address': _address.text.trim(),
                    },
                  )
              as Map<String, dynamic>;
      ref.invalidate(activeListProvider);
      ref.invalidate(ordersProvider);
      if (!mounted) return;
      showInfo(context, s.t('order_placed'));
      context.go('/orders/${j['order_id']}');
    } on ApiException catch (e) {
      if (!mounted) return;
      showError(context, errorText(e, s));
      if (e.code == 'items_unavailable' || e.code == 'list_not_active') {
        ref.invalidate(activeListProvider);
        context.pop();
      } else if (e.code == 'slot_unavailable') {
        _loadSlots();
      }
    } finally {
      if (mounted) setState(() => _busy = false);
    }
  }

  @override
  Widget build(BuildContext context) {
    final s = ref.watch(stringsProvider);
    final branch = ref.watch(branchProvider)!;
    final list = ref.watch(activeListProvider).value ?? ShoppingList.empty;
    final tenant = ref.watch(tenantProvider).value;
    final fee = _fulfilment == 'delivery' ? (tenant?.deliveryFee ?? 0) : 0.0;
    final kinds = ['pickup', 'delivery'].where(branch.supports.contains).toList();
    final canPlace =
        !_busy && !list.isEmpty && _slotId != null && (_fulfilment != 'delivery' || _address.text.trim().length >= 10);
    return Scaffold(
      appBar: AppBar(title: Text(s.t('checkout'))),
      body: ListView(
        padding: const EdgeInsets.all(16),
        children: [
          SegmentedButton<String>(
            segments: [for (final k in kinds) ButtonSegment(value: k, label: Text(s.t(k)))],
            selected: {_fulfilment},
            onSelectionChanged: (v) {
              setState(() {
                _fulfilment = v.first;
                _payment = _fulfilment == 'delivery' ? 'cash_on_delivery' : 'pay_at_counter';
              });
              _loadSlots();
            },
          ),
          const SizedBox(height: 16),
          Text(s.t('slot'), style: Theme.of(context).textTheme.titleSmall),
          if (_slots == null)
            const LinearProgressIndicator()
          else if (_slots!.isEmpty)
            Text(s.t('no_slots'))
          else
            DropdownButton<String>(
              key: const Key('slot'),
              isExpanded: true,
              value: _slotId,
              hint: Text(s.t('slot')),
              items: [
                for (final sl in _slots!) DropdownMenuItem(value: sl.id, child: Text(s.slot(sl.startsAt, sl.endsAt))),
              ],
              onChanged: (v) => setState(() => _slotId = v),
            ),
          if (_fulfilment == 'delivery') ...[
            const SizedBox(height: 12),
            TextField(
              key: const Key('address'),
              controller: _address,
              maxLength: 300,
              maxLines: 2,
              onChanged: (_) => setState(() {}),
              decoration: InputDecoration(labelText: s.t('address')),
            ),
          ],
          const SizedBox(height: 12),
          Text(s.t('sub_policy'), style: Theme.of(context).textTheme.titleSmall),
          RadioGroup<String>(
            groupValue: _subPolicy,
            onChanged: (v) => setState(() => _subPolicy = v ?? 'ask_me'),
            child: Column(
              children: [
                RadioListTile(value: 'ask_me', title: Text(s.t('ask_me'))),
                RadioListTile(value: 'no_substitutions', title: Text(s.t('no_substitutions'))),
              ],
            ),
          ),
          Text(s.t('payment'), style: Theme.of(context).textTheme.titleSmall),
          ListTile(leading: const Icon(Icons.payments_outlined), title: Text(s.t(_payment))),
          const Divider(),
          _row(s.t('subtotal'), s.money(list.total)),
          if (list.savings > 0) _row(s.t('savings'), s.money(list.savings)),
          if (fee > 0) _row(s.t('delivery_fee'), s.money(fee)),
          _row(s.t('total'), s.money(list.total + fee), bold: true),
          const SizedBox(height: 16),
          FilledButton(
            key: const Key('place-order'),
            onPressed: canPlace ? () => _place(list) : null,
            child: Text(s.t('place_order')),
          ),
        ],
      ),
    );
  }

  Widget _row(String a, String b, {bool bold = false}) {
    final style = bold ? const TextStyle(fontWeight: FontWeight.w700) : null;
    return Padding(
      padding: const EdgeInsets.symmetric(vertical: 2),
      child: Row(
        children: [
          Text(a, style: style),
          const Spacer(),
          Text(b, style: style),
        ],
      ),
    );
  }
}
