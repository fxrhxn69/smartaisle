// Typed views over API JSON. Prices, stock and aisles are always rendered from these server values;
// the app never computes a price on its own except summing server line totals for display.

double _d(Object? v) => v == null ? 0 : (v is num ? v.toDouble() : double.tryParse('$v') ?? 0);
double? _dn(Object? v) => v == null ? null : _d(v);
List<String> _strs(Object? v) => v is List ? v.map((e) => '$e').toList() : const [];
List<Map<String, dynamic>> _maps(Object? v) =>
    v is List ? v.whereType<Map>().map((e) => e.cast<String, dynamic>()).toList() : const [];

class Allergen {
  const Allergen(this.code, this.nameEn, this.nameBn);

  final String code;
  final String nameEn;
  final String? nameBn;

  String label(String locale) => locale == 'bn' && (nameBn ?? '').isNotEmpty ? nameBn! : nameEn;
}

class TenantConfig {
  const TenantConfig({
    required this.slug,
    required this.name,
    required this.appName,
    required this.primaryColor,
    required this.defaultLocale,
    required this.aiEnabled,
    required this.deliveryFee,
    required this.allergens,
    required this.dietTags,
    this.logoUrl,
  });

  factory TenantConfig.fromJson(Map<String, dynamic> j) {
    final b = (j['branding'] as Map?)?.cast<String, dynamic>() ?? const {};
    return TenantConfig(
      slug: j['slug'] as String,
      name: j['name'] as String,
      appName: (b['app_name'] as String?) ?? j['name'] as String,
      primaryColor: (b['primary_color'] as String?) ?? '#0B7A4B',
      logoUrl: b['logo_url'] as String?,
      defaultLocale: (j['default_locale'] as String?) ?? 'en',
      aiEnabled: j['ai_enabled'] as bool? ?? false,
      deliveryFee: _d(j['delivery_fee']),
      allergens: _maps(j['allergens'])
          .map((a) => Allergen(a['code'] as String, a['name_en'] as String, a['name_bn'] as String?))
          .toList(),
      dietTags: _strs(j['diet_tags']),
    );
  }

  final String slug;
  final String name;
  final String appName;
  final String primaryColor;
  final String? logoUrl;
  final String defaultLocale;
  final bool aiEnabled;
  final double deliveryFee;
  final List<Allergen> allergens;
  final List<String> dietTags;

  /// Parses "#RRGGBB" into an ARGB int; falls back to the SmartAisle green on bad input.
  int get primaryArgb {
    final hex = primaryColor.replaceFirst('#', '');
    final v = hex.length == 6 ? int.tryParse(hex, radix: 16) : null;
    return 0xFF000000 | (v ?? 0x0B7A4B);
  }
}

class Branch {
  const Branch(this.id, this.name, this.supports, this.address);

  factory Branch.fromJson(Map<String, dynamic> j) =>
      Branch(j['id'] as String, j['name'] as String, _strs(j['supports']), j['address'] as String?);

  final String id;
  final String name;
  final List<String> supports;
  final String? address;
}

/// Product card as returned by list/assistant endpoints (sanitized; no cost or raw stock counts).
class ProductCard {
  const ProductCard({
    required this.productId,
    required this.displayName,
    required this.price,
    required this.stock,
    this.offerPrice,
    this.size,
    this.brand,
    this.aisle,
    this.restockOn,
    this.promoted = false,
    this.nearExpiry = false,
    this.overstock = false,
    this.dietTags = const [],
  });

  factory ProductCard.fromJson(Map<String, dynamic> j) => ProductCard(
    productId: j['product_id'] as String,
    displayName: (j['display_name'] ?? j['name'] ?? '') as String,
    price: _d(j['price']),
    offerPrice: _dn(j['offer_price']),
    stock: (j['stock'] as String?) ?? 'unknown',
    size: j['size'] as String?,
    brand: j['brand'] as String?,
    aisle: j['aisle'] as String?,
    restockOn: j['restock_on'] as String?,
    promoted: j['promoted'] as bool? ?? false,
    nearExpiry: j['near_expiry'] as bool? ?? false,
    overstock: j['overstock'] as bool? ?? false,
    dietTags: _strs(j['diet_tags']),
  );

  final String productId;
  final String displayName;
  final double price;
  final double? offerPrice;
  final String stock;
  final String? size;
  final String? brand;
  final String? aisle;
  final String? restockOn;
  final bool promoted;
  final bool nearExpiry;
  final bool overstock;
  final List<String> dietTags;

  double get unitPrice => offerPrice ?? price;
  bool get onOffer => offerPrice != null && offerPrice! < price;
  bool get available => stock != 'out' && stock != 'unavailable';
}

class ListItem {
  const ListItem({
    required this.card,
    required this.quantity,
    required this.checked,
    required this.source,
    this.reason,
    this.lineTotal = 0,
    this.allergenWarning = const [],
  });

  factory ListItem.fromJson(Map<String, dynamic> j) => ListItem(
    card: ProductCard.fromJson({'display_name': j['product_id'], ...j}),
    quantity: _d(j['quantity']),
    checked: j['checked'] as bool? ?? false,
    source: (j['source'] as String?) ?? 'browse',
    reason: j['reason'] as String?,
    lineTotal: _d(j['line_total']),
    allergenWarning: _strs(j['allergen_warning']),
  );

  final ProductCard card;
  final double quantity;
  final bool checked;
  final String source;
  final String? reason;
  final double lineTotal;
  final List<String> allergenWarning;
}

class ShoppingList {
  const ShoppingList({
    required this.listId,
    required this.version,
    required this.items,
    required this.total,
    required this.savings,
    this.status = 'active',
  });

  factory ShoppingList.fromJson(Map<String, dynamic> j) => ShoppingList(
    listId: j['list_id'] as String?,
    version: (j['version'] as num?)?.toInt() ?? 0,
    status: (j['status'] as String?) ?? 'active',
    items: _maps(j['items']).map(ListItem.fromJson).toList(),
    total: _d(j['estimated_total']),
    savings: _d(j['savings']),
  );

  static const empty = ShoppingList(listId: null, version: 0, items: [], total: 0, savings: 0);

  final String? listId;
  final int version;
  final String status;
  final List<ListItem> items;
  final double total;
  final double savings;

  bool get isEmpty => items.isEmpty;

  /// In-store mode: walk the store aisle by aisle; unchecked first, items without an aisle last.
  List<ListItem> byAisle() {
    final sorted = [...items];
    sorted.sort((a, b) {
      if (a.checked != b.checked) return a.checked ? 1 : -1;
      final x = a.card.aisle, y = b.card.aisle;
      if (x == null && y == null) return a.card.displayName.compareTo(b.card.displayName);
      if (x == null) return 1;
      if (y == null) return -1;
      final c = _naturalCompare(x, y);
      return c != 0 ? c : a.card.displayName.compareTo(b.card.displayName);
    });
    return sorted;
  }
}

/// "A2 / S1" < "A10 / S1": compares digit runs numerically.
int _naturalCompare(String a, String b) {
  final re = RegExp(r'(\d+)|(\D+)');
  final pa = re.allMatches(a).map((m) => m.group(0)!).toList();
  final pb = re.allMatches(b).map((m) => m.group(0)!).toList();
  for (var i = 0; i < pa.length && i < pb.length; i++) {
    final na = int.tryParse(pa[i]), nb = int.tryParse(pb[i]);
    final c = (na != null && nb != null) ? na.compareTo(nb) : pa[i].compareTo(pb[i]);
    if (c != 0) return c;
  }
  return pa.length.compareTo(pb.length);
}

class Substitute {
  const Substitute(this.productId, this.displayName, this.size, this.price, this.stock, this.savingPerItem);

  factory Substitute.fromJson(Map<String, dynamic> j) => Substitute(
    j['product_id'] as String,
    j['display_name'] as String,
    j['size'] as String?,
    _d(j['price']),
    (j['stock'] as String?) ?? '',
    _d(j['saving_per_item']),
  );

  final String productId;
  final String displayName;
  final String? size;
  final double price;
  final String stock;
  final double savingPerItem;
}

class ProposalItem {
  const ProposalItem(this.card, this.quantity, this.lineTotal, this.saving, this.why, this.substitutes);

  factory ProposalItem.fromJson(Map<String, dynamic> j) => ProposalItem(
    ProductCard.fromJson(j),
    _d(j['quantity']),
    _d(j['line_total']),
    _d(j['saving']),
    (j['why'] as String?) ?? '',
    _maps(j['substitutes']).map(Substitute.fromJson).toList(),
  );

  final ProductCard card;
  final double quantity;
  final double lineTotal;
  final double saving;
  final String why;
  final List<Substitute> substitutes;
}

class Proposal {
  const Proposal({
    required this.summary,
    required this.items,
    required this.total,
    required this.savings,
    required this.overBudget,
    required this.unmetNeeds,
    required this.hasPromoted,
    this.budget,
  });

  factory Proposal.fromJson(Map<String, dynamic> j) => Proposal(
    summary: (j['summary'] as String?) ?? '',
    items: _maps(j['items']).map(ProposalItem.fromJson).toList(),
    total: _d(j['total']),
    savings: _d(j['savings']),
    budget: _dn(j['budget']),
    overBudget: j['over_budget'] as bool? ?? false,
    unmetNeeds: _maps(j['unmet_needs']),
    hasPromoted: j['has_promoted'] as bool? ?? false,
  );

  final String summary;
  final List<ProposalItem> items;
  final double total;
  final double savings;
  final double? budget;
  final bool overBudget;
  final List<Map<String, dynamic>> unmetNeeds;
  final bool hasPromoted;
}

class Followup {
  const Followup(this.question, this.options, this.allowFreeText, this.remaining);

  factory Followup.fromJson(Map<String, dynamic> j) => Followup(
    (j['question'] as String?) ?? '',
    _strs(j['options']),
    j['allow_free_text'] as bool? ?? true,
    (j['remaining'] as num?)?.toInt() ?? 0,
  );

  final String question;
  final List<String> options;
  final bool allowFreeText;
  final int remaining;
}

class Slot {
  const Slot(this.id, this.startsAt, this.endsAt, this.free);

  factory Slot.fromJson(Map<String, dynamic> j) => Slot(
    j['slot_id'] as String,
    DateTime.parse(j['starts_at'] as String),
    DateTime.parse(j['ends_at'] as String),
    (j['free'] as num).toInt(),
  );

  final String id;
  final DateTime startsAt;
  final DateTime endsAt;
  final int free;
}

class OrderLine {
  const OrderLine(this.itemId, this.name, this.quantity, this.unitPrice, this.lineTotal, this.status);

  factory OrderLine.fromJson(Map<String, dynamic> j) => OrderLine(
    j['item_id'] as String,
    j['name'] as String,
    _d(j['quantity']),
    _d(j['unit_price']),
    _d(j['line_total']),
    j['status'] as String,
  );

  final String itemId;
  final String name;
  final double quantity;
  final double unitPrice;
  final double lineTotal;
  final String status;
}

class OrderSubstitution {
  const OrderSubstitution(
    this.id,
    this.itemId,
    this.name,
    this.quantity,
    this.priceDiff,
    this.reason,
    this.status,
    this.expiresAt,
  );

  factory OrderSubstitution.fromJson(Map<String, dynamic> j) => OrderSubstitution(
    j['substitution_id'] as String,
    j['item_id'] as String,
    j['name'] as String,
    _d(j['quantity']),
    _d(j['price_diff']),
    (j['reason'] as String?) ?? '',
    j['status'] as String,
    DateTime.parse(j['expires_at'] as String),
  );

  final String id;
  final String itemId;
  final String name;
  final double quantity;
  final double priceDiff;
  final String reason;
  final String status;
  final DateTime expiresAt;

  bool get pending => status == 'proposed';
}

class Order {
  const Order({
    required this.id,
    required this.orderNo,
    required this.status,
    required this.fulfilment,
    required this.total,
    this.subtotal = 0,
    this.savings = 0,
    this.deliveryFee = 0,
    this.slotStart,
    this.slotEnd,
    this.items = const [],
    this.substitutions = const [],
    this.cancellable = false,
    this.requiresAgeCheck = false,
    this.paymentMethod,
    this.branch,
    this.itemCount,
  });

  factory Order.fromJson(Map<String, dynamic> j) {
    final slot = (j['slot'] as Map?)?.cast<String, dynamic>();
    final start = (slot?['starts_at'] ?? j['slot_starts_at']) as String?;
    return Order(
      id: j['order_id'] as String,
      orderNo: j['order_no'] as String,
      status: j['status'] as String,
      fulfilment: j['fulfilment'] as String,
      total: _d(j['total']),
      subtotal: _d(j['subtotal']),
      savings: _d(j['savings']),
      deliveryFee: _d(j['delivery_fee']),
      slotStart: start == null ? null : DateTime.parse(start),
      slotEnd: slot?['ends_at'] == null ? null : DateTime.parse(slot!['ends_at'] as String),
      items: _maps(j['items']).map(OrderLine.fromJson).toList(),
      substitutions: _maps(j['substitutions']).map(OrderSubstitution.fromJson).toList(),
      cancellable: j['cancellable'] as bool? ?? false,
      requiresAgeCheck: j['requires_age_check'] as bool? ?? false,
      paymentMethod: j['payment_method'] as String?,
      branch: j['branch'] as String?,
      itemCount: (j['items'] is num) ? (j['items'] as num).toInt() : null,
    );
  }

  final String id;
  final String orderNo;
  final String status;
  final String fulfilment;
  final double total;
  final double subtotal;
  final double savings;
  final double deliveryFee;
  final DateTime? slotStart;
  final DateTime? slotEnd;
  final List<OrderLine> items;
  final List<OrderSubstitution> substitutions;
  final bool cancellable;
  final bool requiresAgeCheck;
  final String? paymentMethod;
  final String? branch;
  final int? itemCount;

  List<OrderSubstitution> get pendingSubstitutions => substitutions.where((s) => s.pending).toList();
}

class Household {
  const Household({
    this.adults = 1,
    this.children = 0,
    this.allergens = const [],
    this.dietTags = const [],
    this.avoidTerms = const [],
    this.weeklyBudget,
  });

  factory Household.fromJson(Map<String, dynamic> j) => Household(
    adults: (j['adults'] as num?)?.toInt() ?? 1,
    children: (j['children'] as num?)?.toInt() ?? 0,
    allergens: _strs(j['allergens']),
    dietTags: _strs(j['diet_tags']),
    avoidTerms: _strs(j['avoid_terms']),
    weeklyBudget: _dn(j['weekly_budget']),
  );

  final int adults;
  final int children;
  final List<String> allergens;
  final List<String> dietTags;
  final List<String> avoidTerms;
  final double? weeklyBudget;

  Map<String, dynamic> toJson() => {
    'adults': adults,
    'children': children,
    'allergens': allergens,
    'diet_tags': dietTags,
    'avoid_terms': avoidTerms,
    if (weeklyBudget != null) 'weekly_budget': weeklyBudget,
  };

  Household copyWith({int? adults, int? children, List<String>? allergens, List<String>? dietTags}) => Household(
    adults: adults ?? this.adults,
    children: children ?? this.children,
    allergens: allergens ?? this.allergens,
    dietTags: dietTags ?? this.dietTags,
    avoidTerms: avoidTerms,
    weeklyBudget: weeklyBudget,
  );
}
