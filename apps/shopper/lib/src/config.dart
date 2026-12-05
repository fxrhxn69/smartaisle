/// Build-time white-label configuration. One binary per retailer (or one web build per subdomain):
///   flutter run -d chrome --dart-define=API_URL=http://localhost:8000 --dart-define=RETAILER_SLUG=demo-mart
class AppConfig {
  const AppConfig({required this.apiUrl, required this.retailerSlug});

  final String apiUrl;
  final String retailerSlug;

  static const AppConfig fromEnvironment = AppConfig(
    apiUrl: String.fromEnvironment('API_URL', defaultValue: 'http://localhost:8000'),
    retailerSlug: String.fromEnvironment('RETAILER_SLUG', defaultValue: 'demo-mart'),
  );
}
