import 'package:material_ui/material_ui.dart';

import '../i18n.dart';
import '../models.dart';

class StockBadge extends StatelessWidget {
  const StockBadge(this.card, this.s, {super.key});

  final ProductCard card;
  final S s;

  @override
  Widget build(BuildContext context) {
    final (label, color) = switch (card.stock) {
      'in' => (s.t('in_stock'), Colors.green.shade700),
      'low' => (s.t('low_stock'), Colors.orange.shade800),
      'out' => (s.t('out_of_stock'), Colors.red.shade700),
      _ => (s.t('unavailable'), Colors.grey.shade700),
    };
    final extra = card.stock == 'out' && card.restockOn != null
        ? ' · ${s.t('restock_on', {'d': card.restockOn!})}'
        : '';
    return Text(
      '$label$extra',
      style: TextStyle(color: color, fontSize: 12, fontWeight: FontWeight.w600),
    );
  }
}

/// Small pill used for "Promoted", "Offer", "Best before soon". Promotion is always disclosed.
class Tag extends StatelessWidget {
  const Tag(this.text, {super.key, this.color});

  final String text;
  final Color? color;

  @override
  Widget build(BuildContext context) {
    final c = color ?? Theme.of(context).colorScheme.secondary;
    return Container(
      margin: const EdgeInsets.only(right: 4, top: 2),
      padding: const EdgeInsets.symmetric(horizontal: 6, vertical: 2),
      decoration: BoxDecoration(color: c.withValues(alpha: 0.12), borderRadius: BorderRadius.circular(4)),
      child: Text(
        text,
        style: TextStyle(fontSize: 11, color: c, fontWeight: FontWeight.w600),
      ),
    );
  }
}

List<Widget> productTags(ProductCard c, S s) => [
  if (c.promoted) Tag(s.t('promoted'), color: Colors.deepPurple),
  if (c.onOffer) Tag(s.t('on_offer'), color: Colors.teal),
  if (c.nearExpiry) Tag(s.t('near_expiry'), color: Colors.brown),
];

class PriceText extends StatelessWidget {
  const PriceText(this.card, this.s, {super.key});

  final ProductCard card;
  final S s;

  @override
  Widget build(BuildContext context) {
    if (!card.onOffer) return Text(s.money(card.price), style: const TextStyle(fontWeight: FontWeight.w700));
    return Row(
      mainAxisSize: MainAxisSize.min,
      children: [
        Text(s.money(card.offerPrice!), style: const TextStyle(fontWeight: FontWeight.w700)),
        const SizedBox(width: 6),
        Text(
          s.money(card.price),
          style: const TextStyle(decoration: TextDecoration.lineThrough, color: Colors.grey, fontSize: 12),
        ),
      ],
    );
  }
}

class AllergenBanner extends StatelessWidget {
  const AllergenBanner(this.codes, this.s, {super.key, this.labels});

  final List<String> codes;
  final S s;
  final Map<String, String>? labels;

  @override
  Widget build(BuildContext context) {
    if (codes.isEmpty) return const SizedBox.shrink();
    final names = codes.map((c) => labels?[c] ?? c).join(', ');
    return Container(
      key: const Key('allergen-warning'),
      margin: const EdgeInsets.only(top: 4),
      padding: const EdgeInsets.all(6),
      decoration: BoxDecoration(color: Colors.red.shade50, borderRadius: BorderRadius.circular(6)),
      child: Row(
        children: [
          Icon(Icons.warning_amber_rounded, size: 16, color: Colors.red.shade700),
          const SizedBox(width: 6),
          Expanded(
            child: Text(
              s.t('allergen_warning', {'a': names}),
              style: TextStyle(color: Colors.red.shade800, fontSize: 12, fontWeight: FontWeight.w600),
            ),
          ),
        ],
      ),
    );
  }
}

/// One proposed item: price, aisle, stock, "why this?", alternatives and savings.
class ProposalItemTile extends StatelessWidget {
  const ProposalItemTile({super.key, required this.item, required this.s, this.chosenSub, this.onPickSub});

  final ProposalItem item;
  final S s;
  final String? chosenSub;
  final void Function(String? productId)? onPickSub;

  @override
  Widget build(BuildContext context) {
    final c = item.card;
    return Padding(
      padding: const EdgeInsets.symmetric(vertical: 6),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Row(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Expanded(
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    Text(
                      '${s.qty(item.quantity)} × ${c.displayName}${c.size != null ? ' (${c.size})' : ''}',
                      style: const TextStyle(fontWeight: FontWeight.w600),
                    ),
                    Wrap(children: productTags(c, s)),
                    Row(
                      children: [
                        StockBadge(c, s),
                        if (c.aisle != null)
                          Text('  ·  ${s.t('aisle', {'a': c.aisle!})}', style: const TextStyle(fontSize: 12)),
                      ],
                    ),
                  ],
                ),
              ),
              Column(
                crossAxisAlignment: CrossAxisAlignment.end,
                children: [
                  PriceText(c, s),
                  Text(s.money(item.lineTotal), style: const TextStyle(fontSize: 12)),
                  if (item.saving > 0)
                    Text(
                      '${s.t('savings')} ${s.money(item.saving)}',
                      style: TextStyle(fontSize: 11, color: Colors.teal.shade700),
                    ),
                ],
              ),
            ],
          ),
          if (item.why.isNotEmpty)
            Padding(
              padding: const EdgeInsets.only(top: 2),
              child: Text(
                '${s.t('why')} ${item.why}',
                style: const TextStyle(fontSize: 12, fontStyle: FontStyle.italic),
              ),
            ),
          if (item.substitutes.isNotEmpty)
            Wrap(
              spacing: 6,
              children: [
                Text('${s.t('substitutes')}:', style: const TextStyle(fontSize: 12)),
                for (final sub in item.substitutes)
                  ChoiceChip(
                    visualDensity: VisualDensity.compact,
                    label: Text(
                      '${sub.displayName} ${s.money(sub.price)}'
                      '${sub.savingPerItem > 0 ? ' (${s.t('save_each', {'m': s.money(sub.savingPerItem)})})' : ''}',
                      style: const TextStyle(fontSize: 11),
                    ),
                    selected: chosenSub == sub.productId,
                    onSelected: onPickSub == null ? null : (on) => onPickSub!(on ? sub.productId : null),
                  ),
              ],
            ),
        ],
      ),
    );
  }
}

class ProposalCard extends StatefulWidget {
  const ProposalCard({super.key, required this.proposal, required this.s, this.accepted = false, this.onAccept});

  final Proposal proposal;
  final S s;
  final bool accepted;
  final Future<void> Function(Map<String, String> substitutions)? onAccept;

  @override
  State<ProposalCard> createState() => _ProposalCardState();
}

class _ProposalCardState extends State<ProposalCard> {
  final Map<String, String> _subs = {};
  bool _busy = false;

  @override
  Widget build(BuildContext context) {
    final p = widget.proposal;
    final s = widget.s;
    return Card(
      margin: const EdgeInsets.symmetric(vertical: 6),
      child: Padding(
        padding: const EdgeInsets.all(12),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            if (p.summary.isNotEmpty) Text(p.summary, style: const TextStyle(fontWeight: FontWeight.w600)),
            for (final it in p.items)
              ProposalItemTile(
                item: it,
                s: s,
                chosenSub: _subs[it.card.productId],
                onPickSub: widget.accepted
                    ? null
                    : (id) =>
                          setState(() => id == null ? _subs.remove(it.card.productId) : _subs[it.card.productId] = id),
              ),
            for (final u in p.unmetNeeds)
              Padding(
                padding: const EdgeInsets.only(top: 4),
                child: Text(
                  s.t('not_found_honest', {'n': '${u['need']}'}),
                  style: TextStyle(color: Colors.orange.shade900, fontSize: 12),
                ),
              ),
            const Divider(),
            Row(
              children: [
                Text('${s.t('total')}: ${s.money(p.total)}', style: const TextStyle(fontWeight: FontWeight.w700)),
                const SizedBox(width: 8),
                if (p.savings > 0)
                  Text('${s.t('savings')} ${s.money(p.savings)}', style: TextStyle(color: Colors.teal.shade700)),
                const Spacer(),
                if (p.items.isNotEmpty)
                  FilledButton(
                    onPressed: widget.accepted || _busy || widget.onAccept == null
                        ? null
                        : () async {
                            setState(() => _busy = true);
                            try {
                              await widget.onAccept!(Map.of(_subs));
                            } finally {
                              if (mounted) setState(() => _busy = false);
                            }
                          },
                    child: Text(widget.accepted ? s.t('added_to_list') : s.t('add_all')),
                  ),
              ],
            ),
            if (p.overBudget) Text(s.t('over_budget'), style: TextStyle(color: Colors.red.shade700, fontSize: 12)),
            if (p.hasPromoted)
              Text(
                '${s.t('promoted')}: ${p.items.where((i) => i.card.promoted).map((i) => i.card.displayName).join(', ')}',
                style: const TextStyle(fontSize: 11, color: Colors.deepPurple),
              ),
          ],
        ),
      ),
    );
  }
}
