import 'dart:async';

import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:material_ui/material_ui.dart';

import '../api/api_client.dart';
import '../state/providers.dart';
import 'common.dart';

class LoginScreen extends ConsumerStatefulWidget {
  const LoginScreen({super.key});

  @override
  ConsumerState<LoginScreen> createState() => _LoginScreenState();
}

class _LoginScreenState extends ConsumerState<LoginScreen> {
  final _phone = TextEditingController();
  final _code = TextEditingController();
  bool _codeSent = false;
  bool _busy = false;
  String? _error;
  int _resendIn = 0;
  Timer? _timer;

  @override
  void dispose() {
    _timer?.cancel();
    _phone.dispose();
    _code.dispose();
    super.dispose();
  }

  void _countdown(int seconds) {
    _timer?.cancel();
    setState(() => _resendIn = seconds);
    _timer = Timer.periodic(const Duration(seconds: 1), (t) {
      if (!mounted || _resendIn <= 1) {
        t.cancel();
        if (mounted) setState(() => _resendIn = 0);
        return;
      }
      setState(() => _resendIn--);
    });
  }

  Future<void> _run(Future<void> Function() op) async {
    setState(() {
      _busy = true;
      _error = null;
    });
    try {
      await op();
    } on ApiException catch (e) {
      setState(() => _error = e.message);
    } on Exception {
      setState(() => _error = ref.read(stringsProvider).t('error'));
    } finally {
      if (mounted) setState(() => _busy = false);
    }
  }

  Future<void> _send() => _run(() async {
    final r = await ref.read(apiProvider).requestOtp(_phone.text.trim());
    setState(() => _codeSent = true);
    _countdown((r['resend_after'] as num?)?.toInt() ?? 30);
  });

  Future<void> _verify() =>
      _run(() => ref.read(sessionProvider.notifier).verify(_phone.text.trim(), _code.text.trim()));

  @override
  Widget build(BuildContext context) {
    final s = ref.watch(stringsProvider);
    final tenant = ref.watch(tenantProvider).value;
    return Scaffold(
      appBar: AppBar(title: Text(tenant?.appName ?? ''), actions: const [LocaleToggle()]),
      body: Center(
        child: ConstrainedBox(
          constraints: const BoxConstraints(maxWidth: 420),
          child: ListView(
            padding: const EdgeInsets.all(24),
            shrinkWrap: true,
            children: [
              TextField(
                key: const Key('phone'),
                controller: _phone,
                enabled: !_codeSent,
                keyboardType: TextInputType.phone,
                autofillHints: const [AutofillHints.telephoneNumber],
                decoration: InputDecoration(labelText: s.t('phone'), hintText: s.t('phone_hint')),
              ),
              if (_codeSent) ...[
                const SizedBox(height: 12),
                TextField(
                  key: const Key('code'),
                  controller: _code,
                  keyboardType: TextInputType.number,
                  maxLength: 6,
                  autofillHints: const [AutofillHints.oneTimeCode],
                  decoration: InputDecoration(labelText: s.t('code')),
                ),
              ],
              if (_error != null) Text(_error!, style: TextStyle(color: Theme.of(context).colorScheme.error)),
              const SizedBox(height: 16),
              if (!_codeSent)
                FilledButton(onPressed: _busy ? null : _send, child: Text(s.t('send_code')))
              else ...[
                FilledButton(onPressed: _busy ? null : _verify, child: Text(s.t('verify'))),
                Wrap(
                  alignment: WrapAlignment.spaceBetween,
                  children: [
                    TextButton(
                      onPressed: _busy ? null : () => setState(() => _codeSent = false),
                      child: Text(s.t('change_number')),
                    ),
                    TextButton(
                      onPressed: _busy || _resendIn > 0 ? null : _send,
                      child: Text(_resendIn > 0 ? s.t('resend_in', {'s': _resendIn}) : s.t('send_code')),
                    ),
                  ],
                ),
              ],
            ],
          ),
        ),
      ),
    );
  }
}

/// Separate, explicit, default-off consents (personalization and marketing are independent).
class ConsentScreen extends ConsumerStatefulWidget {
  const ConsentScreen({super.key});

  @override
  ConsumerState<ConsentScreen> createState() => _ConsentScreenState();
}

class _ConsentScreenState extends ConsumerState<ConsentScreen> {
  bool _personalization = false;
  bool _marketing = false;
  bool _busy = false;

  @override
  Widget build(BuildContext context) {
    final s = ref.watch(stringsProvider);
    return Scaffold(
      appBar: AppBar(title: Text(s.t('consent_title'))),
      body: ListView(
        padding: const EdgeInsets.all(16),
        children: [
          Text(s.t('consent_body')),
          const SizedBox(height: 12),
          SwitchListTile(
            key: const Key('consent-personalization'),
            value: _personalization,
            onChanged: (v) => setState(() => _personalization = v),
            title: Text(s.t('consent_personalization')),
            subtitle: Text(s.t('consent_personalization_desc')),
          ),
          SwitchListTile(
            key: const Key('consent-marketing'),
            value: _marketing,
            onChanged: (v) => setState(() => _marketing = v),
            title: Text(s.t('consent_marketing')),
            subtitle: Text(s.t('consent_marketing_desc')),
          ),
          const SizedBox(height: 16),
          FilledButton(
            onPressed: _busy
                ? null
                : () async {
                    setState(() => _busy = true);
                    try {
                      await ref
                          .read(sessionProvider.notifier)
                          .saveConsents(personalization: _personalization, marketing: _marketing);
                    } on Exception {
                      if (context.mounted) showError(context, s.t('error'));
                    } finally {
                      if (mounted) setState(() => _busy = false);
                    }
                  },
            child: Text(s.t('continue')),
          ),
        ],
      ),
    );
  }
}

class BranchPickerScreen extends ConsumerWidget {
  const BranchPickerScreen({super.key});

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    final s = ref.watch(stringsProvider);
    final branches = ref.watch(branchesProvider);
    return Scaffold(
      appBar: AppBar(title: Text(s.t('choose_branch')), actions: const [LocaleToggle()]),
      body: AsyncBody(
        value: branches,
        onRetry: () => ref.invalidate(branchesProvider),
        builder: (list) => ListView(
          children: [
            for (final b in list)
              ListTile(
                leading: const Icon(Icons.storefront),
                title: Text(b.name),
                subtitle: Text(
                  [b.address ?? '', b.supports.map(s.t).join(' · ')].where((x) => x.isNotEmpty).join('\n'),
                ),
                onTap: () => ref.read(branchProvider.notifier).select(b),
              ),
          ],
        ),
      ),
    );
  }
}
