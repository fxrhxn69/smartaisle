import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:material_ui/material_ui.dart';

import '../models.dart';
import '../state/providers.dart';
import 'common.dart';
import 'orders_screen.dart' show confirm;

class ProfileScreen extends ConsumerWidget {
  const ProfileScreen({super.key});

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    final s = ref.watch(stringsProvider);
    final branch = ref.watch(branchProvider);
    return ListView(
      padding: const EdgeInsets.all(16),
      children: [
        const _HouseholdCard(),
        const SizedBox(height: 12),
        const _ConsentsCard(),
        const SizedBox(height: 12),
        Card(
          child: Column(
            children: [
              ListTile(
                leading: const Icon(Icons.language),
                title: Text(s.t('language')),
                trailing: const LocaleToggle(),
              ),
              ListTile(
                leading: const Icon(Icons.storefront),
                title: Text(branch?.name ?? ''),
                subtitle: Text(s.t('choose_branch')),
                onTap: () => ref.read(branchProvider.notifier).select(null),
              ),
              ListTile(
                leading: const Icon(Icons.download),
                title: Text(s.t('export_data')),
                onTap: () async {
                  try {
                    final j = await ref.read(apiProvider).post('/v1/me/data-export') as Map<String, dynamic>;
                    if (context.mounted) showInfo(context, s.t('export_ready', {'n': j.length}));
                  } on Exception catch (e) {
                    if (context.mounted) showError(context, errorText(e, s));
                  }
                },
              ),
              ListTile(
                leading: const Icon(Icons.logout),
                title: Text(s.t('logout')),
                onTap: () => ref.read(sessionProvider.notifier).logout(),
              ),
              ListTile(
                leading: Icon(Icons.delete_forever, color: Theme.of(context).colorScheme.error),
                title: Text(s.t('delete_account'), style: TextStyle(color: Theme.of(context).colorScheme.error)),
                onTap: () async {
                  if (!await confirm(context, s.t('delete_confirm'), s)) return;
                  try {
                    await ref.read(sessionProvider.notifier).deleteAccount();
                  } on Exception catch (e) {
                    if (context.mounted) showError(context, errorText(e, s));
                  }
                },
              ),
            ],
          ),
        ),
      ],
    );
  }
}

class _HouseholdCard extends ConsumerStatefulWidget {
  const _HouseholdCard();

  @override
  ConsumerState<_HouseholdCard> createState() => _HouseholdCardState();
}

class _HouseholdCardState extends ConsumerState<_HouseholdCard> {
  Household? _edit;
  bool _busy = false;

  Future<void> _save() async {
    final s = ref.read(stringsProvider);
    setState(() => _busy = true);
    try {
      await ref.read(apiProvider).put('/v1/households/me/profile', body: _edit!.toJson());
      ref.invalidate(householdProvider);
      ref.invalidate(activeListProvider); // allergen warnings depend on the profile
      if (mounted) showInfo(context, s.t('saved'));
    } on Exception catch (e) {
      if (mounted) showError(context, errorText(e, s));
    } finally {
      if (mounted) setState(() => _busy = false);
    }
  }

  @override
  Widget build(BuildContext context) {
    final s = ref.watch(stringsProvider);
    final tenant = ref.watch(tenantProvider).value;
    final hh = ref.watch(householdProvider);
    return Card(
      child: Padding(
        padding: const EdgeInsets.all(12),
        child: AsyncBody<Household>(
          value: hh,
          onRetry: () => ref.invalidate(householdProvider),
          builder: (h) {
            final e = _edit ??= h;
            Widget counter(String label, int v, void Function(int) set, {int min = 0}) => Row(
              children: [
                Text(label),
                const Spacer(),
                IconButton(
                  onPressed: v > min ? () => setState(() => set(v - 1)) : null,
                  icon: const Icon(Icons.remove),
                ),
                Text('$v'),
                IconButton(onPressed: v < 30 ? () => setState(() => set(v + 1)) : null, icon: const Icon(Icons.add)),
              ],
            );
            return Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Text(s.t('household'), style: Theme.of(context).textTheme.titleMedium),
                counter(s.t('adults'), e.adults, (v) => _edit = e.copyWith(adults: v), min: 1),
                counter(s.t('children'), e.children, (v) => _edit = e.copyWith(children: v)),
                Text(s.t('allergies'), style: Theme.of(context).textTheme.titleSmall),
                Wrap(
                  spacing: 6,
                  children: [
                    for (final a in tenant?.allergens ?? const <Allergen>[])
                      FilterChip(
                        key: Key('allergen-${a.code}'),
                        label: Text(a.label(s.locale)),
                        selected: e.allergens.contains(a.code),
                        onSelected: (on) => setState(
                          () => _edit = e.copyWith(
                            allergens: on ? [...e.allergens, a.code] : e.allergens.where((x) => x != a.code).toList(),
                          ),
                        ),
                      ),
                  ],
                ),
                const SizedBox(height: 8),
                Text(s.t('diet'), style: Theme.of(context).textTheme.titleSmall),
                Wrap(
                  spacing: 6,
                  children: [
                    for (final d in tenant?.dietTags ?? const <String>[])
                      FilterChip(
                        label: Text(d.replaceAll('_', ' ')),
                        selected: e.dietTags.contains(d),
                        onSelected: (on) => setState(
                          () => _edit = e.copyWith(
                            dietTags: on ? [...e.dietTags, d] : e.dietTags.where((x) => x != d).toList(),
                          ),
                        ),
                      ),
                  ],
                ),
                Align(
                  alignment: Alignment.centerRight,
                  child: FilledButton(onPressed: _busy ? null : _save, child: Text(s.t('save'))),
                ),
              ],
            );
          },
        ),
      ),
    );
  }
}

class _ConsentsCard extends ConsumerWidget {
  const _ConsentsCard();

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    final s = ref.watch(stringsProvider);
    Future<void> set(String key, bool v) async {
      try {
        await ref.read(apiProvider).put('/v1/me/consents', body: {key: v});
      } on Exception catch (e) {
        if (context.mounted) showError(context, errorText(e, s));
      }
      ref.invalidate(consentsProvider);
    }

    return Card(
      child: AsyncBody<Map<String, bool>>(
        value: ref.watch(consentsProvider),
        builder: (c) => Column(
          children: [
            ListTile(title: Text(s.t('privacy'), style: Theme.of(context).textTheme.titleMedium)),
            SwitchListTile(
              value: c['personalization'] ?? false,
              onChanged: (v) => set('personalization', v),
              title: Text(s.t('consent_personalization')),
              subtitle: Text(s.t('consent_personalization_desc')),
            ),
            SwitchListTile(
              value: c['marketing'] ?? false,
              onChanged: (v) => set('marketing', v),
              title: Text(s.t('consent_marketing')),
              subtitle: Text(s.t('consent_marketing_desc')),
            ),
          ],
        ),
      ),
    );
  }
}
