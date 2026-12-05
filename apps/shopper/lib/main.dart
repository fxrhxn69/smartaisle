import 'package:flutter/widgets.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:intl/date_symbol_data_local.dart';

import 'src/api/api_client.dart';
import 'src/api/token_store.dart';
import 'src/app.dart';
import 'src/config.dart';
import 'src/state/providers.dart';

Future<void> main() async {
  WidgetsFlutterBinding.ensureInitialized();
  await initializeDateFormatting('en_US');
  await initializeDateFormatting('bn');
  final api = ApiClient(config: AppConfig.fromEnvironment, store: SecureTokenStore());
  await api.init();
  runApp(ProviderScope(overrides: [apiProvider.overrideWithValue(api)], child: const ShopperApp()));
}
