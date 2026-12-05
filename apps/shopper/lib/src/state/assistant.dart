import 'package:flutter_riverpod/flutter_riverpod.dart';

import '../api/api_client.dart';
import '../api/sse.dart';
import '../models.dart';
import 'providers.dart';

/// One bubble in the conversation.
sealed class ChatEntry {
  const ChatEntry();
}

class UserEntry extends ChatEntry {
  const UserEntry(this.text);
  final String text;
}

class AssistantText extends ChatEntry {
  const AssistantText(this.text);
  final String text;
}

class FollowupEntry extends ChatEntry {
  const FollowupEntry(this.followup);
  final Followup followup;
}

class ProposalEntry extends ChatEntry {
  const ProposalEntry(this.proposal, {this.accepted = false});
  final Proposal proposal;
  final bool accepted;
}

class NoticeEntry extends ChatEntry {
  const NoticeEntry(this.code, this.message);
  final String code;
  final String message;
}

class ChatState {
  const ChatState({this.sessionId, this.entries = const [], this.busy = false, this.activity});

  final String? sessionId;
  final List<ChatEntry> entries;
  final bool busy;
  final String? activity; // last tool name while the assistant works

  ChatState copyWith({
    String? sessionId,
    List<ChatEntry>? entries,
    bool? busy,
    String? activity,
    bool clearActivity = false,
  }) => ChatState(
    sessionId: sessionId ?? this.sessionId,
    entries: entries ?? this.entries,
    busy: busy ?? this.busy,
    activity: clearActivity ? null : (activity ?? this.activity),
  );

  /// The follow-up currently awaiting an answer (chips are shown only for the latest one).
  Followup? get openFollowup {
    for (final e in entries.reversed) {
      if (e is FollowupEntry) return e.followup;
      if (e is UserEntry) return null;
    }
    return null;
  }
}

/// Applies one server event to the chat. Pure, so it is unit-tested without a network.
ChatState applyEvent(ChatState s, SseEvent ev) {
  final d = ev.data;
  switch (ev.type) {
    case 'text':
      return s.copyWith(entries: [...s.entries, AssistantText((d['text'] as String?) ?? '')]);
    case 'followup':
      return s.copyWith(entries: [...s.entries, FollowupEntry(Followup.fromJson(d))]);
    case 'proposal':
      return s.copyWith(entries: [...s.entries, ProposalEntry(Proposal.fromJson(d))]);
    case 'notice':
      return s.copyWith(
        entries: [...s.entries, NoticeEntry((d['code'] as String?) ?? '', (d['message'] as String?) ?? '')],
      );
    case 'tool':
      return s.copyWith(activity: d['name'] as String?);
    case 'done':
      return s.copyWith(busy: false, clearActivity: true);
    default:
      return s; // 'user' echo and future event types are ignored
  }
}

class AssistantController extends Notifier<ChatState> {
  @override
  ChatState build() {
    ref.watch(branchProvider); // new store => new conversation
    ref.watch(localeProvider);
    return const ChatState();
  }

  ApiClient get _api => ref.read(apiProvider);

  Future<void> send(String text) async {
    final msg = text.trim();
    if (msg.isEmpty || state.busy) return;
    state = state.copyWith(entries: [...state.entries, UserEntry(msg)], busy: true);
    try {
      var sid = state.sessionId;
      if (sid == null) {
        final branch = ref.read(branchProvider)!;
        final j = await _api.post(
          '/v1/assistant/sessions',
          body: {'branch_id': branch.id, 'locale': ref.read(localeProvider)},
        ) as Map<String, dynamic>;
        sid = j['session_id'] as String;
        state = state.copyWith(sessionId: sid);
      }
      await for (final ev in _api.postSse('/v1/assistant/sessions/$sid/messages', {'text': msg})) {
        state = applyEvent(state, ev);
      }
    } on ApiException catch (e) {
      final restart = e.code == 'session_closed' || e.code == 'session_limit';
      state = ChatState(
        sessionId: restart ? null : state.sessionId,
        entries: [...state.entries, NoticeEntry(e.code, e.message)],
      );
    } on Exception {
      state = state.copyWith(entries: [...state.entries, const NoticeEntry('network', '')]);
    } finally {
      if (state.busy) state = state.copyWith(busy: false, clearActivity: true);
    }
  }

  /// Adds the server-held proposal to the list (the server re-validates every item for the household).
  Future<int> accept(Proposal p, {Map<String, String> substitutions = const {}}) async {
    final sid = state.sessionId;
    if (sid == null) return 0;
    final j = await _api.post(
      '/v1/assistant/sessions/$sid/proposal/accept',
      body: {'substitutions': substitutions},
    ) as Map<String, dynamic>;
    state = state.copyWith(
      entries: [
        for (final e in state.entries)
          if (e is ProposalEntry && identical(e.proposal, p)) ProposalEntry(p, accepted: true) else e,
      ],
    );
    ref.invalidate(activeListProvider);
    return ((j['added'] as List?) ?? const []).length;
  }

  void reset() => state = const ChatState();
}

final assistantProvider = NotifierProvider<AssistantController, ChatState>(AssistantController.new);
