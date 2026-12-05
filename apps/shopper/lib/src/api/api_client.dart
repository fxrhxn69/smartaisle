import 'dart:async';
import 'dart:convert';

import 'package:flutter/foundation.dart';
import 'package:http/http.dart' as http;
import 'package:uuid/uuid.dart';

import '../config.dart';
import 'sse.dart';
import 'token_store.dart';

class ApiException implements Exception {
  ApiException(this.status, this.code, this.message, [this.details]);

  final int status;
  final String code;
  final String message;
  final Object? details;

  bool get isUnauthorized => status == 401;

  @override
  String toString() => 'ApiException($status, $code)';
}

/// HTTP client for the SmartAisle API: retailer + device headers, in-memory access token, refresh-token
/// rotation on 401 (single-flight), uniform error mapping. Never logs request/response bodies (PII, OTPs).
class ApiClient {
  ApiClient({required this.config, required this.store, http.Client? httpClient}) : _http = httpClient ?? http.Client();

  static const _kRefresh = 'sa_refresh_token';
  static const _kDevice = 'sa_device_id';

  final AppConfig config;
  final TokenStore store;
  final http.Client _http;

  String? _access;
  String? _refresh;
  late String deviceId;
  Future<bool>? _refreshing;

  /// Called when the session can no longer be refreshed (revoked, expired, other device).
  VoidCallback? onSessionExpired;

  bool get hasSession => _refresh != null;

  Future<void> init() async {
    var dev = await store.read(_kDevice);
    if (dev == null) {
      dev = 'dev_${const Uuid().v4().replaceAll('-', '')}';
      await store.write(_kDevice, dev);
    }
    deviceId = dev;
    _refresh = await store.read(_kRefresh);
  }

  Uri _uri(String path, [Map<String, Object?>? query]) {
    final q = <String, dynamic>{};
    query?.forEach((k, v) {
      if (v == null) return;
      q[k] = v is Iterable ? v.map((e) => '$e').toList() : '$v';
    });
    return Uri.parse('${config.apiUrl}$path').replace(queryParameters: q.isEmpty ? null : q);
  }

  Map<String, String> _headers({bool auth = true, Map<String, String>? extra}) => {
    'Content-Type': 'application/json',
    'Accept': 'application/json',
    'X-Retailer-Slug': config.retailerSlug,
    'X-Device-Id': deviceId,
    if (auth && _access != null) 'Authorization': 'Bearer $_access',
    ...?extra,
  };

  Future<dynamic> get(String path, {Map<String, Object?>? query}) => _send('GET', path, query: query);
  Future<dynamic> post(String path, {Object? body, Map<String, Object?>? query, Map<String, String>? headers}) =>
      _send('POST', path, body: body, query: query, headers: headers);
  Future<dynamic> put(String path, {Object? body}) => _send('PUT', path, body: body);
  Future<dynamic> patch(String path, {Object? body, Map<String, Object?>? query}) =>
      _send('PATCH', path, body: body, query: query);
  Future<dynamic> delete(String path, {Map<String, Object?>? query}) => _send('DELETE', path, query: query);

  Future<dynamic> _send(
    String method,
    String path, {
    Object? body,
    Map<String, Object?>? query,
    Map<String, String>? headers,
    bool auth = true,
  }) async {
    if (auth && _access == null && _refresh != null) await _doRefresh();
    var res = await _raw(method, path, body: body, query: query, headers: headers, auth: auth);
    if (auth && res.statusCode == 401 && _refresh != null && await _doRefresh()) {
      res = await _raw(method, path, body: body, query: query, headers: headers, auth: auth);
    }
    return _decode(res);
  }

  Future<http.Response> _raw(
    String method,
    String path, {
    Object? body,
    Map<String, Object?>? query,
    Map<String, String>? headers,
    bool auth = true,
  }) {
    final req = http.Request(method, _uri(path, query))..headers.addAll(_headers(auth: auth, extra: headers));
    if (body != null) req.body = jsonEncode(body);
    return _http.send(req).then(http.Response.fromStream);
  }

  dynamic _decode(http.Response res) {
    final text = utf8.decode(res.bodyBytes);
    final json = text.isEmpty ? null : _tryJson(text);
    if (res.statusCode >= 200 && res.statusCode < 300) return json;
    final err = (json is Map && json['error'] is Map) ? json['error'] as Map : const {};
    throw ApiException(
      res.statusCode,
      (err['code'] as String?) ?? 'http_${res.statusCode}',
      (err['message'] as String?) ?? 'Request failed',
      err['details'],
    );
  }

  static dynamic _tryJson(String text) {
    try {
      return jsonDecode(text);
    } on FormatException {
      return null;
    }
  }

  Future<bool> _doRefresh() {
    return _refreshing ??= () async {
      try {
        final res = await _raw(
          'POST',
          '/v1/auth/refresh',
          body: {'refresh_token': _refresh, 'device_id': deviceId},
          auth: false,
        );
        if (res.statusCode != 200) {
          await _clear();
          onSessionExpired?.call();
          return false;
        }
        await _store(jsonDecode(utf8.decode(res.bodyBytes)) as Map<String, dynamic>);
        return true;
      } finally {
        _refreshing = null;
      }
    }();
  }

  Future<void> _store(Map<String, dynamic> tokens) async {
    _access = tokens['access_token'] as String;
    _refresh = tokens['refresh_token'] as String;
    await store.write(_kRefresh, _refresh!);
  }

  Future<void> _clear() async {
    _access = null;
    _refresh = null;
    await store.delete(_kRefresh);
  }

  // ---------------------------------------------------------------- auth

  Future<Map<String, dynamic>> requestOtp(String phone) async =>
      await _send('POST', '/v1/auth/otp/request', body: {'phone': phone, 'device_id': deviceId}, auth: false)
          as Map<String, dynamic>;

  Future<bool> verifyOtp(String phone, String code) async {
    final res = await _send(
      'POST',
      '/v1/auth/otp/verify',
      body: {'phone': phone, 'code': code, 'device_id': deviceId, 'platform': kIsWeb ? 'web' : 'android'},
      auth: false,
    ) as Map<String, dynamic>;
    await _store(res);
    return res['is_new'] as bool? ?? false;
  }

  Future<void> logout() async {
    final refresh = _refresh;
    if (refresh != null) {
      try {
        await post('/v1/auth/logout', body: {'refresh_token': refresh});
      } on Exception {
        // Best effort: local tokens are cleared regardless.
      }
    }
    await _clear();
  }

  /// Drops local credentials after server-side account deletion.
  Future<void> forget() => _clear();

  // ---------------------------------------------------------------- streaming

  /// POST that returns `text/event-stream` (assistant turns).
  Stream<SseEvent> postSse(String path, Object body) async* {
    if (_access == null && _refresh != null) await _doRefresh();
    Future<http.StreamedResponse> open() {
      final req = http.Request('POST', _uri(path))
        ..headers.addAll(_headers(extra: {'Accept': 'text/event-stream'}))
        ..body = jsonEncode(body);
      return _http.send(req);
    }

    var res = await open();
    if (res.statusCode == 401 && _refresh != null && await _doRefresh()) res = await open();
    if (res.statusCode != 200) {
      _decode(await http.Response.fromStream(res));
      return;
    }
    yield* parseSse(res.stream);
  }
}
