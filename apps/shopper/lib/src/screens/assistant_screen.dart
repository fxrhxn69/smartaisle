import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:material_ui/material_ui.dart';

import '../state/assistant.dart';
import '../state/providers.dart';
import '../widgets/product_widgets.dart';
import 'common.dart';

class AssistantScreen extends ConsumerStatefulWidget {
  const AssistantScreen({super.key});

  @override
  ConsumerState<AssistantScreen> createState() => _AssistantScreenState();
}

class _AssistantScreenState extends ConsumerState<AssistantScreen> {
  final _input = TextEditingController();
  final _scroll = ScrollController();

  @override
  void dispose() {
    _input.dispose();
    _scroll.dispose();
    super.dispose();
  }

  void _send([String? text]) {
    final msg = text ?? _input.text;
    _input.clear();
    ref.read(assistantProvider.notifier).send(msg);
  }

  @override
  Widget build(BuildContext context) {
    final s = ref.watch(stringsProvider);
    final tenant = ref.watch(tenantProvider).value;
    final chat = ref.watch(assistantProvider);
    ref.listen(assistantProvider, (_, _) {
      WidgetsBinding.instance.addPostFrameCallback((_) {
        if (_scroll.hasClients) _scroll.jumpTo(_scroll.position.maxScrollExtent);
      });
    });
    if (tenant != null && !tenant.aiEnabled) {
      return Center(
        child: Padding(padding: const EdgeInsets.all(24), child: Text(s.t('ai_off'))),
      );
    }
    final open = chat.openFollowup;
    return Column(
      children: [
        Expanded(
          child: ListView(
            controller: _scroll,
            padding: const EdgeInsets.all(12),
            children: [
              for (final e in chat.entries) _entry(context, e),
              if (chat.busy)
                Padding(
                  padding: const EdgeInsets.all(8),
                  child: Row(
                    children: [
                      const SizedBox(width: 16, height: 16, child: CircularProgressIndicator(strokeWidth: 2)),
                      const SizedBox(width: 8),
                      Text(s.t('thinking')),
                    ],
                  ),
                ),
            ],
          ),
        ),
        if (open != null && open.options.isNotEmpty && !chat.busy)
          SizedBox(
            height: 48,
            child: ListView(
              scrollDirection: Axis.horizontal,
              padding: const EdgeInsets.symmetric(horizontal: 8),
              children: [
                for (final o in open.options)
                  Padding(
                    padding: const EdgeInsets.only(right: 6),
                    child: ActionChip(key: Key('followup-$o'), label: Text(o), onPressed: () => _send(o)),
                  ),
              ],
            ),
          ),
        SafeArea(
          top: false,
          child: Padding(
            padding: const EdgeInsets.fromLTRB(8, 4, 8, 8),
            child: Row(
              children: [
                Expanded(
                  child: TextField(
                    key: const Key('chat-input'),
                    controller: _input,
                    maxLength: 1000,
                    minLines: 1,
                    maxLines: 4,
                    textInputAction: TextInputAction.send,
                    onSubmitted: chat.busy ? null : (_) => _send(),
                    decoration: InputDecoration(hintText: s.t('ask_hint'), counterText: ''),
                  ),
                ),
                IconButton(
                  tooltip: s.t('send'),
                  onPressed: chat.busy ? null : () => _send(),
                  icon: const Icon(Icons.send),
                ),
              ],
            ),
          ),
        ),
      ],
    );
  }

  Widget _entry(BuildContext context, ChatEntry e) {
    final s = ref.read(stringsProvider);
    final scheme = Theme.of(context).colorScheme;
    Widget bubble(String text, {required bool mine}) => Align(
      alignment: mine ? Alignment.centerRight : Alignment.centerLeft,
      child: Container(
        margin: const EdgeInsets.symmetric(vertical: 4),
        padding: const EdgeInsets.all(10),
        constraints: const BoxConstraints(maxWidth: 520),
        decoration: BoxDecoration(
          color: mine ? scheme.primaryContainer : scheme.surfaceContainerHighest,
          borderRadius: BorderRadius.circular(12),
        ),
        child: Text(text),
      ),
    );
    return switch (e) {
      UserEntry(:final text) => bubble(text, mine: true),
      AssistantText(:final text) => bubble(text, mine: false),
      FollowupEntry(:final followup) => bubble(followup.question, mine: false),
      NoticeEntry(:final code, :final message) => Padding(
        padding: const EdgeInsets.symmetric(vertical: 4),
        child: Text(
          message.isNotEmpty ? message : s.t(code == 'network' ? 'error' : code),
          style: TextStyle(color: scheme.error, fontSize: 12),
        ),
      ),
      ProposalEntry(:final proposal, :final accepted) => ProposalCard(
        proposal: proposal,
        s: s,
        accepted: accepted,
        onAccept: (subs) async {
          try {
            await ref.read(assistantProvider.notifier).accept(proposal, substitutions: subs);
            if (context.mounted) showInfo(context, s.t('added_to_list'));
          } on Exception catch (err) {
            if (context.mounted) showError(context, errorText(err, s));
          }
        },
      ),
    };
  }
}
