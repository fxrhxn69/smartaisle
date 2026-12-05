import 'dart:async';

import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:material_ui/material_ui.dart';

import '../api/api_client.dart';
import '../models.dart';
import '../state/providers.dart';
import '../widgets/product_widgets.dart';
import 'common.dart';

/// Catalogue search row (`/v1/catalogue/products`) mapped onto the shared card model.
ProductCard catalogueCard(Map<String, dynamic> j, String locale) => ProductCard(
  productId: j['id'] as String,
  displayName: locale == 'bn' && (j['name_bn'] as String? ?? '').isNotEmpty
      ? j['name_bn'] as String
      : j['name_en'] as String,
  price: double.tryParse('${j['price'] ?? 0}') ?? 0,
  offerPrice: j['offer_price'] == null ? null : double.tryParse('${j['offer_price']}'),
  stock: (j['stock_status'] as String?) ?? 'unknown',
  size: '${j['unit_size']} ${j['unit']}',
  brand: j['brand'] as String?,
  aisle: j['aisle'] == null ? null : [j['aisle'], j['shelf']].whereType<String>().join(' / '),
  restockOn: j['next_restock_at'] as String?,
  promoted: j['is_promoted'] as bool? ?? false,
  dietTags: ((j['diet_tags'] as List?) ?? const []).map((e) => '$e').toList(),
);

class BrowseScreen extends ConsumerStatefulWidget {
  const BrowseScreen({super.key});

  @override
  ConsumerState<BrowseScreen> createState() => _BrowseScreenState();
}

class _BrowseScreenState extends ConsumerState<BrowseScreen> {
  final _q = TextEditingController();
  Timer? _debounce;
  List<Map<String, dynamic>> _rows = const [];
  bool _loading = false;

  @override
  void initState() {
    super.initState();
    _search();
  }

  @override
  void dispose() {
    _debounce?.cancel();
    _q.dispose();
    super.dispose();
  }

  Future<void> _search() async {
    final branch = ref.read(branchProvider);
    if (branch == null) return;
    setState(() => _loading = true);
    try {
      final q = _q.text.trim();
      final j =
          await ref
                  .read(apiProvider)
                  .get('/v1/catalogue/products', query: {'branch_id': branch.id, if (q.isNotEmpty) 'q': q, 'limit': 40})
              as Map<String, dynamic>;
      if (mounted) setState(() => _rows = (j['items'] as List).cast<Map<String, dynamic>>());
    } on Exception catch (e) {
      if (mounted) showError(context, errorText(e, ref.read(stringsProvider)));
    } finally {
      if (mounted) setState(() => _loading = false);
    }
  }

  @override
  Widget build(BuildContext context) {
    final s = ref.watch(stringsProvider);
    final locale = ref.watch(localeProvider);
    return Column(
      children: [
        Padding(
          padding: const EdgeInsets.all(8),
          child: TextField(
            controller: _q,
            decoration: InputDecoration(prefixIcon: const Icon(Icons.search), hintText: s.t('search_products')),
            onChanged: (_) {
              _debounce?.cancel();
              _debounce = Timer(const Duration(milliseconds: 350), _search);
            },
          ),
        ),
        if (_loading) const LinearProgressIndicator(),
        Expanded(
          child: _rows.isEmpty && !_loading
              ? Center(child: Text(s.t('no_results')))
              : ListView.separated(
                  itemCount: _rows.length,
                  separatorBuilder: (_, _) => const Divider(height: 1),
                  itemBuilder: (context, i) {
                    final c = catalogueCard(_rows[i], locale);
                    return ListTile(
                      title: Text(c.displayName),
                      subtitle: Column(
                        crossAxisAlignment: CrossAxisAlignment.start,
                        children: [
                          Text([c.brand, c.size].whereType<String>().join(' · '), style: const TextStyle(fontSize: 12)),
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
                      trailing: Column(
                        mainAxisAlignment: MainAxisAlignment.center,
                        crossAxisAlignment: CrossAxisAlignment.end,
                        children: [PriceText(c, s)],
                      ),
                      onTap: () => showModalBottomSheet<void>(
                        context: context,
                        isScrollControlled: true,
                        builder: (_) => ProductSheet(productId: c.productId),
                      ),
                    );
                  },
                ),
        ),
      ],
    );
  }
}

/// Product detail: description, allergens (with household warning), other branches, add-to-list.
class ProductSheet extends ConsumerStatefulWidget {
  const ProductSheet({super.key, required this.productId});

  final String productId;

  @override
  ConsumerState<ProductSheet> createState() => _ProductSheetState();
}

class _ProductSheetState extends ConsumerState<ProductSheet> {
  Map<String, dynamic>? _p;
  Object? _error;
  double _qty = 1;

  @override
  void initState() {
    super.initState();
    _load();
  }

  Future<void> _load() async {
    try {
      final branch = ref.read(branchProvider)!;
      final j =
          await ref.read(apiProvider).get('/v1/catalogue/products/${widget.productId}', query: {'branch_id': branch.id})
              as Map<String, dynamic>;
      if (mounted) setState(() => _p = j);
    } on Exception catch (e) {
      if (mounted) setState(() => _error = e);
    }
  }

  Future<void> _add() async {
    final s = ref.read(stringsProvider);
    final tenant = ref.read(tenantProvider).value;
    final labels = {for (final a in tenant?.allergens ?? const <Allergen>[]) a.code: a.label(s.locale)};
    try {
      final r = await ref.read(activeListProvider.notifier).add(widget.productId, quantity: _qty);
      if (!mounted) return;
      Navigator.of(context).pop();
      if (r.allergenWarning.isNotEmpty) {
        showError(context, s.t('allergen_added', {'a': r.allergenWarning.map((c) => labels[c] ?? c).join(', ')}));
      } else {
        showInfo(context, s.t('added_to_list'));
      }
    } on ApiException catch (e) {
      if (mounted) showError(context, errorText(e, s));
    }
  }

  @override
  Widget build(BuildContext context) {
    final s = ref.watch(stringsProvider);
    final locale = ref.watch(localeProvider);
    final tenant = ref.watch(tenantProvider).value;
    final labels = {for (final a in tenant?.allergens ?? const <Allergen>[]) a.code: a.label(locale)};
    if (_error != null) return SizedBox(height: 200, child: Center(child: Text(errorText(_error!, s))));
    final p = _p;
    if (p == null) return const SizedBox(height: 200, child: Center(child: CircularProgressIndicator()));
    final c = catalogueCard(p, locale);
    final warn = ((p['allergen_warning'] as List?) ?? const []).map((e) => '$e').toList();
    final allergens = <String>{
      ...((p['allergens'] as List?) ?? const []).map((e) => '$e'),
      ...((p['may_contain'] as List?) ?? const []).map((e) => '$e'),
    };
    final others = ((p['other_branches'] as List?) ?? const []).cast<Map<String, dynamic>>();
    return SafeArea(
      child: Padding(
        padding: const EdgeInsets.all(16),
        child: Column(
          mainAxisSize: MainAxisSize.min,
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Text(c.displayName, style: Theme.of(context).textTheme.titleLarge),
            Text([c.brand, c.size].whereType<String>().join(' · ')),
            Wrap(children: productTags(c, s)),
            const SizedBox(height: 8),
            Row(children: [PriceText(c, s), const SizedBox(width: 12), StockBadge(c, s)]),
            if (c.aisle != null) Text(s.t('aisle', {'a': c.aisle!})),
            if ((p['description'] as String? ?? '').isNotEmpty)
              Padding(padding: const EdgeInsets.only(top: 8), child: Text(p['description'] as String)),
            if (allergens.isNotEmpty)
              Padding(
                padding: const EdgeInsets.only(top: 8),
                child: Text(
                  s.t('allergen_warning', {'a': allergens.map((a) => labels[a] ?? a).join(', ')}),
                  style: const TextStyle(fontSize: 12),
                ),
              ),
            AllergenBanner(warn, s, labels: labels),
            if (p['min_age'] != null) Text(s.t('age_restricted'), style: const TextStyle(fontSize: 12)),
            if (c.stock == 'out' && others.isNotEmpty)
              Text(
                others
                    .map((o) => '${o['branch_name']}: ${s.t(o['stock_status'] == 'low' ? 'low_stock' : 'in_stock')}')
                    .join('\n'),
                style: const TextStyle(fontSize: 12),
              ),
            Text(s.t('not_medical'), style: const TextStyle(fontSize: 10, color: Colors.grey)),
            const SizedBox(height: 12),
            Row(
              children: [
                IconButton(onPressed: _qty > 1 ? () => setState(() => _qty--) : null, icon: const Icon(Icons.remove)),
                Text(s.qty(_qty)),
                IconButton(onPressed: _qty < 50 ? () => setState(() => _qty++) : null, icon: const Icon(Icons.add)),
                const Spacer(),
                FilledButton.icon(
                  key: const Key('add-to-list'),
                  onPressed: _add,
                  icon: const Icon(Icons.add_shopping_cart),
                  label: Text(s.t('add')),
                ),
              ],
            ),
          ],
        ),
      ),
    );
  }
}
