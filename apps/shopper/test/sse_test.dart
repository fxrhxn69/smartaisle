import 'dart:async';
import 'dart:convert';

import 'package:flutter_test/flutter_test.dart';
import 'package:smartaisle_shopper/src/api/sse.dart';

Future<List<SseEvent>> parseChunks(List<String> chunks) =>
    Stream.fromIterable(chunks).transform(const SseParser()).toList();

void main() {
  test('parses events split across arbitrary chunk boundaries', () async {
    const raw =
        'event: text\ndata: {"type":"text","text":"Hello"}\n\n'
        'event: done\ndata: {"type":"done","followups_asked":1}\n\n';
    for (var cut = 1; cut < raw.length; cut++) {
      final out = await parseChunks([raw.substring(0, cut), raw.substring(cut)]);
      expect(out.map((e) => e.type), ['text', 'done'], reason: 'cut at $cut');
      expect(out.first.data['text'], 'Hello');
    }
  });

  test('handles CRLF, comments, multi-line data and missing trailing blank line', () async {
    final out = await parseChunks([
      ': keep-alive\r\n',
      'event: notice\r\ndata: {"type":"notice",\r\ndata: "code":"x"}\r\n\r\n',
      'event: done\ndata: {"type":"done"}',
    ]);
    expect(out.map((e) => e.type), ['notice', 'done']);
    expect(out.first.data['code'], 'x');
  });

  test('skips malformed JSON instead of failing the stream', () async {
    final out = await parseChunks(['data: {not json\n\n', 'event: done\ndata: {"type":"done"}\n\n']);
    expect(out.single.type, 'done');
  });

  test('decodes UTF-8 Bangla split inside a multi-byte character', () async {
    final bytes = utf8.encode('event: text\ndata: {"type":"text","text":"চাল"}\n\n');
    final out = await parseSse(Stream.fromIterable([bytes.sublist(0, 40), bytes.sublist(40)])).toList();
    expect(out.single.data['text'], 'চাল');
  });
}
