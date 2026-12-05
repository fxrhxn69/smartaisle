import 'dart:async';
import 'dart:convert';

/// One Server-Sent Event: `event:` name and the JSON-decoded `data:` payload.
class SseEvent {
  const SseEvent(this.event, this.data);

  final String event;
  final Map<String, dynamic> data;

  String get type => (data['type'] as String?) ?? event;
}

/// Incremental SSE parser (WHATWG event-stream subset used by the API): handles chunks split anywhere,
/// CRLF/LF line endings, multi-line `data:` fields, comments and unknown fields. Malformed JSON payloads
/// are skipped rather than crashing the stream (the server never sends them; a proxy might truncate).
class SseParser extends StreamTransformerBase<String, SseEvent> {
  const SseParser();

  @override
  Stream<SseEvent> bind(Stream<String> stream) async* {
    var buffer = '';
    var event = 'message';
    final data = <String>[];

    SseEvent? dispatch() {
      if (data.isEmpty) {
        event = 'message';
        return null;
      }
      final raw = data.join('\n');
      final name = event;
      data.clear();
      event = 'message';
      try {
        final decoded = jsonDecode(raw);
        if (decoded is Map<String, dynamic>) return SseEvent(name, decoded);
      } on FormatException {
        return null;
      }
      return null;
    }

    /// Applies one line; returns true when it ends an event (blank line).
    bool feed(String line) {
      if (line.endsWith('\r')) line = line.substring(0, line.length - 1);
      if (line.isEmpty) return true;
      if (line.startsWith(':')) return false;
      final colon = line.indexOf(':');
      final field = colon < 0 ? line : line.substring(0, colon);
      var value = colon < 0 ? '' : line.substring(colon + 1);
      if (value.startsWith(' ')) value = value.substring(1);
      if (field == 'event') {
        event = value;
      } else if (field == 'data') {
        data.add(value);
      }
      return false;
    }

    await for (final chunk in stream) {
      buffer += chunk;
      while (true) {
        final nl = buffer.indexOf('\n');
        if (nl < 0) break;
        final line = buffer.substring(0, nl);
        buffer = buffer.substring(nl + 1);
        if (feed(line)) {
          final ev = dispatch();
          if (ev != null) yield ev;
        }
      }
    }
    // Lenient end of stream: a final event without its trailing blank line is still delivered.
    if (buffer.isNotEmpty) feed(buffer);
    final ev = dispatch();
    if (ev != null) yield ev;
  }
}

Stream<SseEvent> parseSse(Stream<List<int>> bytes) => bytes.transform(utf8.decoder).transform(const SseParser());
