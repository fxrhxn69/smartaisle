import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:material_ui/material_ui.dart';

import '../api/api_client.dart';
import '../i18n.dart';
import '../state/providers.dart';

void showError(BuildContext context, String message) =>
    ScaffoldMessenger.of(context).showSnackBar(SnackBar(content: Text(message)));

void showInfo(BuildContext context, String message) =>
    ScaffoldMessenger.of(context).showSnackBar(SnackBar(content: Text(message)));

/// Maps API errors to friendly, localized text (server messages are English-only and PII-free).
String errorText(Object e, S s) {
  if (e is ApiException) {
    if (S.hasKey(e.code)) return s.t(e.code);
    return e.message;
  }
  return s.t('error');
}

class AsyncBody<T> extends ConsumerWidget {
  const AsyncBody({super.key, required this.value, required this.builder, this.onRetry});

  final AsyncValue<T> value;
  final Widget Function(T data) builder;
  final VoidCallback? onRetry;

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    final s = ref.watch(stringsProvider);
    return value.when(
      data: builder,
      loading: () => const Center(child: CircularProgressIndicator()),
      error: (e, _) => Center(
        child: Column(
          mainAxisSize: MainAxisSize.min,
          children: [
            Text(errorText(e, s)),
            if (onRetry != null) TextButton(onPressed: onRetry, child: Text(s.t('retry'))),
          ],
        ),
      ),
    );
  }
}

class LocaleToggle extends ConsumerWidget {
  const LocaleToggle({super.key});

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    final locale = ref.watch(localeProvider);
    return TextButton(
      key: const Key('locale-toggle'),
      onPressed: () => ref.read(localeProvider.notifier).set(locale == 'en' ? 'bn' : 'en'),
      child: Text(locale == 'en' ? 'বাংলা' : 'English'),
    );
  }
}
