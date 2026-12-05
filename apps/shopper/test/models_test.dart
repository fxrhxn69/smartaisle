import 'package:flutter_test/flutter_test.dart';
import 'package:smartaisle_shopper/src/api/sse.dart';
import 'package:smartaisle_shopper/src/app.dart';
import 'package:smartaisle_shopper/src/i18n.dart';
import 'package:smartaisle_shopper/src/models.dart';
import 'package:smartaisle_shopper/src/state/assistant.dart';
import 'package:smartaisle_shopper/src/state/providers.dart';

Map<String, dynamic> item(String id, String aisle, {bool checked = false}) => {
  'product_id': id,
  'display_name': id,
  'price': 10,
  'offer_price': null,
  'stock': 'in',
  'aisle': aisle,
  'quantity': 1,
  'checked': checked,
  'source': 'browse',
  'line_total': 10,
  'allergen_warning': <String>[],
};

void main() {
  test('tenant branding colour parses and falls back safely', () {
    TenantConfig t(String c) => TenantConfig.fromJson({
      'slug': 'x',
      'name': 'X',
      'branding': {'primary_color': c},
      'allergens': [],
      'diet_tags': [],
    });
    expect(t('#112233').primaryArgb, 0xFF112233);
    expect(t('garbage').primaryArgb, 0xFF0B7A4B);
  });

  test('in-store mode sorts by aisle naturally, checked items last', () {
    final list = ShoppingList.fromJson({
      'list_id': 'l',
      'version': 3,
      'estimated_total': 40,
      'savings': 0,
      'items': [item('a', 'A10 / S1'), item('b', 'A2 / S1'), item('c', 'A1', checked: true), item('d', 'B1')],
    });
    expect(list.byAisle().map((i) => i.card.productId), ['b', 'a', 'd', 'c']);
    expect(list.version, 3);
  });

  test('proposal keeps promotion disclosure, why, substitutes and honest unmet needs', () {
    final p = Proposal.fromJson({
      'summary': 'Breakfast',
      'total': 300,
      'savings': 20,
      'over_budget': false,
      'has_promoted': true,
      'unmet_needs': [
        {'need': 'gluten-free bread', 'reason': 'no_match'},
      ],
      'items': [
        {
          'product_id': 'p1',
          'display_name': 'Eggs',
          'price': 150,
          'offer_price': 130,
          'stock': 'low',
          'aisle': 'C3',
          'promoted': true,
          'quantity': 1,
          'line_total': 130,
          'saving': 20,
          'why': 'Near expiry deal',
          'substitutes': [
            {
              'product_id': 'p2',
              'display_name': 'Duck eggs',
              'size': '6 pcs',
              'price': 170,
              'stock': 'in',
              'saving_per_item': -40,
            },
          ],
        },
      ],
    });
    final it = p.items.single;
    expect(it.card.promoted && it.card.onOffer, isTrue);
    expect(it.card.unitPrice, 130);
    expect(it.why, 'Near expiry deal');
    expect(it.substitutes.single.displayName, 'Duck eggs');
    expect(p.unmetNeeds.single['need'], 'gluten-free bread');
  });

  test('order parses pending substitutions', () {
    final o = Order.fromJson({
      'order_id': 'o',
      'order_no': 'DM-1',
      'status': 'awaiting_substitution',
      'fulfilment': 'pickup',
      'total': 100,
      'slot': {'starts_at': '2026-12-06T10:00:00+06:00', 'ends_at': '2026-12-06T12:00:00+06:00'},
      'items': [
        {'item_id': 'i', 'name': 'Rice', 'quantity': 2, 'unit_price': 50, 'line_total': 100, 'status': 'unavailable'},
      ],
      'substitutions': [
        {
          'substitution_id': 's',
          'item_id': 'i',
          'name': 'Dal',
          'quantity': 2,
          'price_diff': -10,
          'reason': 'OOS',
          'status': 'proposed',
          'expires_at': '2026-12-06T09:30:00+06:00',
        },
      ],
    });
    expect(o.pendingSubstitutions.single.priceDiff, -10);
    expect(o.slotStart!.toUtc().hour, 4);
  });

  test('chat state applies server events; follow-up chips only for the latest question', () {
    var s = const ChatState(busy: true);
    s = applyEvent(
      s,
      const SseEvent('followup', {
        'type': 'followup',
        'question': 'How many?',
        'options': ['2', '4'],
        'allow_free_text': true,
        'remaining': 3,
      }),
    );
    expect(s.openFollowup!.options, ['2', '4']);
    s = s.copyWith(entries: [...s.entries, const UserEntry('4')]);
    expect(s.openFollowup, isNull);
    s = applyEvent(s, const SseEvent('tool', {'type': 'tool', 'name': 'search_products'}));
    expect(s.activity, 'search_products');
    s = applyEvent(s, const SseEvent('proposal', {'type': 'proposal', 'items': [], 'total': 0, 'savings': 0}));
    s = applyEvent(s, const SseEvent('done', {'type': 'done'}));
    expect(s.busy, isFalse);
    expect(s.entries.whereType<ProposalEntry>(), hasLength(1));
  });

  test('routing guards', () {
    expect(redirectFor(AuthState.signedOut, false, '/'), '/login');
    expect(redirectFor(AuthState.needsConsent, false, '/'), '/consent');
    expect(redirectFor(AuthState.signedIn, false, '/checkout'), '/branch');
    expect(redirectFor(AuthState.signedIn, true, '/login'), '/');
    expect(redirectFor(AuthState.signedIn, true, '/orders/x'), isNull);
  });

  test('bilingual strings with fallback and placeholders', () {
    expect(const S('bn').t('checkout'), 'চেকআউট');
    expect(const S('bn').t('list_changed'), const S('en').t('list_changed'));
    expect(const S('en').t('aisle', {'a': 'B4'}), 'Aisle B4');
    expect(const S('en').money(1234.5), '৳1,234.50');
  });
}
