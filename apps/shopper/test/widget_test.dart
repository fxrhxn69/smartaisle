import 'dart:convert';

import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:material_ui/material_ui.dart';
import 'package:smartaisle_shopper/src/api/api_client.dart';
import 'package:smartaisle_shopper/src/api/token_store.dart';
import 'package:smartaisle_shopper/src/config.dart';
import 'package:smartaisle_shopper/src/i18n.dart';
import 'package:smartaisle_shopper/src/models.dart';
import 'package:smartaisle_shopper/src/screens/auth_screens.dart';
import 'package:smartaisle_shopper/src/screens/list_screen.dart';
import 'package:smartaisle_shopper/src/state/providers.dart';
import 'package:smartaisle_shopper/src/widgets/product_widgets.dart';

const tenant = {
  'slug': 'demo-mart',
  'name': 'Demo Mart',
  'ai_enabled': true,
  'delivery_fee': 60,
  'default_locale': 'en',
  'branding': {'app_name': 'Demo Mart', 'primary_color': '#0B7A4B'},
  'allergens': [
    {'code': 'peanut', 'name_en': 'Peanut', 'name_bn': 'চিনাবাদাম'},
  ],
  'diet_tags': ['halal'],
};

http.Response jsonRes(Object body, [int status = 200]) =>
    http.Response.bytes(utf8.encode(jsonEncode(body)), status, headers: {'content-type': 'application/json'});

Future<ApiClient> fakeApi(Map<String, Object> routes, {List<http.Request>? seen}) async {
  final api = ApiClient(
    config: const AppConfig(apiUrl: 'http://api.test', retailerSlug: 'demo-mart'),
    store: MemoryTokenStore(),
    httpClient: MockClient((req) async {
      seen?.add(req);
      final body = routes['${req.method} ${req.url.path}'];
      return body == null
          ? jsonRes({
              'error': {'code': 'not_found', 'message': 'nope'},
            }, 404)
          : jsonRes(body);
    }),
  );
  await api.init();
  return api;
}

Widget host(ApiClient api, Widget child, {Branch? branch}) => ProviderScope(
  overrides: [
    apiProvider.overrideWithValue(api),
    if (branch != null) branchProvider.overrideWith(() => _FixedBranch(branch)),
  ],
  child: MaterialApp(home: Scaffold(body: child)),
);

class _FixedBranch extends BranchNotifier {
  _FixedBranch(this.b);
  final Branch b;
  @override
  Branch? build() => b;
}

void main() {
  testWidgets('proposal card discloses promotion, shows why/aisle/stock and sends chosen substitute', (t) async {
    final p = Proposal.fromJson({
      'summary': 'Tea time',
      'total': 130,
      'savings': 20,
      'has_promoted': true,
      'over_budget': false,
      'unmet_needs': [
        {'need': 'sugar-free biscuits', 'reason': 'no_match'},
      ],
      'items': [
        {
          'product_id': 'p1',
          'display_name': 'Tea Biscuits',
          'price': 150,
          'offer_price': 130,
          'stock': 'in',
          'aisle': 'B4 / S2',
          'promoted': true,
          'quantity': 1,
          'line_total': 130,
          'saving': 20,
          'why': 'On offer and in stock',
          'substitutes': [
            {
              'product_id': 'p2',
              'display_name': 'Marie',
              'size': '200 g',
              'price': 90,
              'stock': 'in',
              'saving_per_item': 40,
            },
          ],
        },
      ],
    });
    Map<String, String>? sent;
    await t.pumpWidget(
      MaterialApp(
        home: Scaffold(
          body: SingleChildScrollView(
            child: ProposalCard(proposal: p, s: const S('en'), onAccept: (subs) async => sent = subs),
          ),
        ),
      ),
    );
    expect(find.text('Promoted'), findsOneWidget);
    expect(find.textContaining('On offer and in stock'), findsOneWidget);
    expect(find.textContaining('Aisle B4 / S2'), findsOneWidget);
    expect(find.text('In stock'), findsOneWidget);
    expect(find.textContaining('sugar-free biscuits'), findsOneWidget);
    await t.tap(find.textContaining('Marie'));
    await t.pump();
    await t.tap(find.text('Add to my list'));
    await t.pump();
    expect(sent, {'p1': 'p2'});
  });

  testWidgets('list shows the household allergen warning on items the shopper chose', (t) async {
    final api = await fakeApi({
      'GET /v1/tenant': tenant,
      'GET /v1/lists/active': {
        'list_id': 'l1',
        'version': 2,
        'status': 'active',
        'estimated_total': 95,
        'savings': 0,
        'items': [
          {
            'product_id': 'p9',
            'display_name': 'Salted Peanuts',
            'price': 95,
            'offer_price': null,
            'stock': 'in',
            'aisle': 'C1',
            'quantity': 1,
            'checked': false,
            'source': 'browse',
            'line_total': 95,
            'allergen_warning': ['peanut'],
          },
        ],
      },
    });
    await t.pumpWidget(host(api, const ListScreen(), branch: const Branch('b1', 'Gulshan', ['pickup'], null)));
    await t.pumpAndSettle();
    expect(find.text('Salted Peanuts'), findsOneWidget);
    expect(find.byKey(const Key('allergen-warning')), findsOneWidget);
    expect(find.textContaining('Peanut'), findsWidgets);
  });

  testWidgets('OTP login sends device id and stores the session; consents default off', (t) async {
    final seen = <http.Request>[];
    final api = await fakeApi({
      'GET /v1/tenant': tenant,
      'POST /v1/auth/otp/request': {'status': 'sent', 'expires_in': 300, 'resend_after': 30},
      'POST /v1/auth/otp/verify': {
        'access_token': 'a',
        'refresh_token': 'r' * 48,
        'token_type': 'bearer',
        'expires_in': 900,
        'shopper_id': 's1',
        'is_new': true,
      },
    }, seen: seen);
    late WidgetRef captured;
    await t.pumpWidget(
      host(
        api,
        Consumer(
          builder: (context, ref, _) {
            captured = ref;
            return ref.watch(sessionProvider) == AuthState.needsConsent ? const ConsentScreen() : const LoginScreen();
          },
        ),
      ),
    );
    await t.pumpAndSettle();
    await t.enterText(find.byKey(const Key('phone')), '01712345678');
    await t.tap(find.text('Send code'));
    await t.pumpAndSettle();
    await t.enterText(find.byKey(const Key('code')), '123456');
    await t.tap(find.text('Verify'));
    await t.pumpAndSettle();
    expect(captured.read(sessionProvider), AuthState.needsConsent);
    expect(api.hasSession, isTrue);
    final verify = seen.firstWhere((r) => r.url.path == '/v1/auth/otp/verify');
    expect(jsonDecode(verify.body)['device_id'], api.deviceId);
    expect(verify.headers['X-Retailer-Slug'], 'demo-mart');
    for (final k in ['consent-personalization', 'consent-marketing']) {
      expect(t.widget<SwitchListTile>(find.byKey(Key(k))).value, isFalse);
    }
    // Let the resend countdown timer finish so the test ends cleanly.
    await t.pump(const Duration(seconds: 31));
  });
}
