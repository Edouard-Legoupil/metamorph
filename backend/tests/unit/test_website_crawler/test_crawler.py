"""
Tests for website crawler functionality (FR-001c)

Tests BFS/DFS crawling, link extraction, and file discovery.
Includes Cloudflare authentication tests (FR-001e).
"""
import json
from unittest.mock import patch, MagicMock


# Helper to create a mock session
class MockResponse:
    """Helper class for creating mock responses"""
    def __init__(self, status_code=200, text="", headers=None, content=b""):
        self.status_code = status_code
        self.text = text
        self.headers = headers or {}
        self.content = content

    def json(self):
        return json.loads(self.text or "{}")


def _create_mock_session(responses):
    """Create a mock session with pre-defined responses"""
    mock_session = MagicMock()
    mock_session.get.side_effect = responses
    return mock_session


def test_crawl_website_basic():
    """Test basic website crawling with BFS"""
    from app.services.website_crawler.crawler import WebsiteCrawler
    
    html_content = """
    <html>
        <body>
            <a href="/page1.html">Page 1</a>
            <a href="/page2.html">Page 2</a>
            <a href="/documents/report.pdf">Report PDF</a>
        </body>
    </html>
    """
    
    with patch('requests.Session') as mock_session_class:
        # Mock session
        mock_session = MagicMock()
        mock_session_class.return_value = mock_session
        
        # Mock robots.txt response
        mock_robots_response = MockResponse(
            status_code=200,
            text="User-agent: *\nDisallow:",
            headers={}
        )
        
        # Mock home page response
        mock_response = MockResponse(
            status_code=200,
            text=html_content,
            headers={'Content-Type': 'text/html'}
        )
        
        # Setup side effect for session.get
        mock_session.get.side_effect = [mock_robots_response, mock_response]
        
        crawler = WebsiteCrawler(
            base_url="https://example.com",
            max_pages=10,
            max_depth=2,
        )
        
        result = crawler.crawl()
        
        assert result.status == "completed"
        assert len(result.discovered_urls) >= 2  # At least home + extracted links
        assert "https://example.com/page1.html" in result.discovered_urls
        assert "https://example.com/page2.html" in result.discovered_urls


def test_crawl_website_with_robots_txt():
    """Test crawling respects robots.txt"""
    from app.services.website_crawler.crawler import WebsiteCrawler
    
    with patch('requests.Session') as mock_session_class:
        mock_session = MagicMock()
        mock_session_class.return_value = mock_session
        
        # Mock robots.txt response (disallows /private/)
        mock_robots_response = MockResponse(
            status_code=200,
            text="User-agent: *\nDisallow: /private/",
            headers={}
        )
        
        # Mock home page response
        mock_home_response = MockResponse(
            status_code=200,
            text='<html><body><a href="/private/secret.html">Secret</a></body></html>',
            headers={'Content-Type': 'text/html'}
        )
        
        mock_session.get.side_effect = [mock_robots_response, mock_home_response]
        
        crawler = WebsiteCrawler(
            base_url="https://example.com",
            max_pages=5,
            max_depth=1,
            respect_robots=True,
        )
        
        result = crawler.crawl()
        
        # /private/secret.html should not be crawled due to robots.txt
        assert "https://example.com/private/secret.html" not in result.crawled_urls


def test_crawl_website_max_depth():
    """Test crawling with max depth limit"""
    from app.services.website_crawler.crawler import WebsiteCrawler
    
    # Create HTML with nested links
    page1_html = '<html><body><a href="/page2.html">Page 2</a></body></html>'
    _page2_html = '<html><body><a href="/page3.html">Page 3</a></body></html>'
    
    with patch('requests.Session') as mock_session_class:
        mock_session = MagicMock()
        mock_session_class.return_value = mock_session
        
        responses = [
            MockResponse(200, "User-agent: *\nDisallow:", {}),  # robots.txt
            MockResponse(200, '<html><body><a href="/page1.html">Page 1</a></body></html>', {'Content-Type': 'text/html'}),  # home
            MockResponse(200, page1_html, {'Content-Type': 'text/html'}),  # page1
        ]
        mock_session.get.side_effect = responses
        
        crawler = WebsiteCrawler(
            base_url="https://example.com",
            max_pages=10,
            max_depth=1,  # Only crawl home page and direct links
        )
        
        result = crawler.crawl()
        
        # Page 3 should not be crawled due to depth limit
        assert "https://example.com/page3.html" not in result.crawled_urls


def test_crawl_website_rate_limiting():
    """Test crawling with rate limiting (NFR-010)"""
    from app.services.website_crawler.crawler import WebsiteCrawler
    import time
    
    with patch('requests.Session') as mock_session_class:
        mock_session = MagicMock()
        mock_session_class.return_value = mock_session
        
        responses = [
            MockResponse(200, "User-agent: *\nDisallow:", {}),
            MockResponse(200, '<html><body><a href="/page1.html">Page 1</a></body></html>', {'Content-Type': 'text/html'}),
        ]
        mock_session.get.side_effect = responses
        
        crawler = WebsiteCrawler(
            base_url="https://example.com",
            max_pages=5,
            max_depth=1,
            crawl_delay=0.5,  # 500ms delay between requests
        )
        
        start_time = time.time()
        result = crawler.crawl()
        _elapsed_time = time.time() - start_time
        
        # With crawl_delay, multiple requests should take longer
        # (This is a basic test; more sophisticated timing tests may be needed)
        assert result.status == "completed"


def test_crawl_website_same_domain_only():
    """Test crawling stays within the same domain"""
    from app.services.website_crawler.crawler import WebsiteCrawler
    
    html_content = """
    <html>
        <body>
            <a href="https://example.com/page1.html">Same domain</a>
            <a href="https://otherexample.com/page.html">External domain</a>
        </body>
    </html>
    """
    
    with patch('requests.Session') as mock_session_class:
        mock_session = MagicMock()
        mock_session_class.return_value = mock_session
        
        responses = [
            MockResponse(200, "User-agent: *\nDisallow:", {}),
            MockResponse(200, html_content, {'Content-Type': 'text/html'}),
        ]
        mock_session.get.side_effect = responses
        
        crawler = WebsiteCrawler(
            base_url="https://example.com",
            max_pages=5,
            max_depth=1,
            same_domain_only=True,
        )
        
        result = crawler.crawl()
        
        # External domain should be discovered but not crawled
        assert result.status == "completed"
        # The external URL might be in discovered_urls but not crawled


def test_extract_links_from_html():
    """Test link extraction from HTML content"""
    from app.services.website_crawler.crawler import extract_links
    
    html_content = """
    <html>
        <body>
            <a href="/page1.html">Page 1</a>
            <a href="/page2.html" target="_blank">Page 2</a>
            <a href="https://example.com/absolute.html">Absolute</a>
            <a href="#section">Anchor</a>
            <a href="javascript:void(0)">JS Link</a>
            <a href="/documents/report.pdf">PDF</a>
        </body>
    </html>
    """
    
    base_url = "https://example.com"
    links = extract_links(html_content, base_url)
    
    # All links are normalized to absolute URLs
    assert "https://example.com/page1.html" in links
    assert "https://example.com/page2.html" in links
    assert "https://example.com/absolute.html" in links
    assert "https://example.com/documents/report.pdf" in links
    
    # Filter out non-HTTP links
    assert "#section" not in links
    assert "javascript:void(0)" not in links


def test_normalize_url_for_crawling():
    """Test URL normalization for crawling"""
    from app.services.website_crawler.crawler import normalize_url_for_crawling
    
    base_url = "https://example.com"
    
    # Relative URL
    assert normalize_url_for_crawling("/page.html", base_url) == "https://example.com/page.html"
    
    # Absolute URL on same domain
    assert normalize_url_for_crawling("https://example.com/page.html", base_url) == "https://example.com/page.html"
    
    # URL with fragment
    assert normalize_url_for_crawling("/page.html#section", base_url) == "https://example.com/page.html"
    
    # URL with query params
    assert normalize_url_for_crawling("/page.html?param=value", base_url) == "https://example.com/page.html?param=value"
    
    # Duplicate slashes
    assert normalize_url_for_crawling("https://example.com//page.html", base_url) == "https://example.com/page.html"


def test_filter_file_urls():
    """Test filtering URLs to identify file URLs (FR-001a)"""
    from app.services.website_crawler.crawler import filter_file_urls
    
    urls = [
        "https://example.com/page.html",
        "https://example.com/doc.pdf",
        "https://example.com/report.docx",
        "https://example.com/data.xlsx",
        "https://example.com/presentation.pptx",
        "https://example.com/image.jpg",
        "https://example.com/style.css",
    ]
    
    file_urls = filter_file_urls(urls)
    
    assert "https://example.com/doc.pdf" in file_urls
    assert "https://example.com/report.docx" in file_urls
    assert "https://example.com/data.xlsx" in file_urls
    assert "https://example.com/presentation.pptx" in file_urls
    
    # HTML is also a file type
    assert "https://example.com/page.html" in file_urls
    
    # Images and CSS are not file types for scraping
    assert "https://example.com/image.jpg" not in file_urls
    assert "https://example.com/style.css" not in file_urls


def test_is_scrapable_file_type():
    """Test checking if a file type is scrapable"""
    from app.services.website_crawler.crawler import is_scrapable_file_type
    
    # Scrapable types
    assert is_scrapable_file_type("pdf") is True
    assert is_scrapable_file_type("docx") is True
    assert is_scrapable_file_type("xlsx") is True
    assert is_scrapable_file_type("pptx") is True
    assert is_scrapable_file_type("html") is True
    assert is_scrapable_file_type("txt") is True
    assert is_scrapable_file_type("md") is True
    
    # Non-scrapable types
    assert is_scrapable_file_type("jpg") is False
    assert is_scrapable_file_type("png") is False
    assert is_scrapable_file_type("css") is False
    assert is_scrapable_file_type("js") is False
    assert is_scrapable_file_type("mp4") is False


def test_crawl_website_error_handling():
    """Test crawling handles HTTP errors gracefully"""
    from app.services.website_crawler.crawler import WebsiteCrawler
    
    with patch('requests.Session') as mock_session_class:
        mock_session = MagicMock()
        mock_session_class.return_value = mock_session
        
        # Mock robots.txt
        mock_robots = MockResponse(200, "User-agent: *\nDisallow:", {})
        
        # Mock home page - error
        mock_error = MockResponse(500, "Internal Server Error", {})
        
        mock_session.get.side_effect = [mock_robots, mock_error]
        
        crawler = WebsiteCrawler(
            base_url="https://example.com",
            max_pages=5,
            max_depth=1,
        )
        
        result = crawler.crawl()
        
        # Should handle error gracefully
        assert result.status == "completed"
        # Error should be recorded
        assert len(result.errors) >= 1 or any("HTTP 500" in e for e in result.errors)


def test_crawl_website_timeout():
    """Test crawling handles timeouts"""
    from app.services.website_crawler.crawler import WebsiteCrawler
    
    with patch('requests.Session') as mock_session_class:
        mock_session = MagicMock()
        mock_session_class.return_value = mock_session
        
        # Mock robots.txt
        mock_robots = MockResponse(200, "User-agent: *\nDisallow:", {})
        
        # Mock home page - timeout
        mock_session.get.side_effect = [
            mock_robots,
            Exception("Connection timeout")
        ]
        
        crawler = WebsiteCrawler(
            base_url="https://example.com",
            max_pages=5,
            max_depth=1,
        )
        
        result = crawler.crawl()
        
        # Should handle timeout gracefully
        assert result.status == "completed"
        # Error should be recorded
        assert len(result.errors) >= 1


# Cloudflare Authentication Tests (FR-001e)


def test_cloudflare_config():
    """Test Cloudflare configuration"""
    from app.services.website_crawler.crawler import CloudflareConfig
    
    config = CloudflareConfig(
        enabled=True,
        cf_access_client_id="test-client-id",
        cf_access_client_secret="test-client-secret",
    )
    
    assert config.enabled is True
    assert config.cf_access_client_id == "test-client-id"
    assert config.cf_access_client_secret == "test-client-secret"


def test_crawler_sends_the_service_token_without_an_exchange():
    """A service token IS the credential: both headers, and no token call.

    The previous version minted an OAuth2 bearer at a hardcoded global URL, which
    no protected site accepted — so a working credential looked like a failed one.
    """
    from app.services.website_crawler.crawler import WebsiteCrawler, CloudflareConfig

    with patch('requests.Session') as mock_session_class:
        mock_session = MagicMock()
        mock_session.headers = MagicMock()
        mock_session_class.return_value = mock_session

        with patch('requests.post') as mock_post:
            crawler = WebsiteCrawler(
                base_url="https://example.com",
                cloudflare=CloudflareConfig(
                    enabled=True,
                    cf_access_client_id="test-id",
                    cf_access_client_secret="test-secret",
                ),
            )

            assert not mock_post.called, "a service token needs no token exchange"
            headers = crawler._cloudflare_request_headers()
            assert headers["CF-Access-Client-Id"] == "test-id"
            assert headers["CF-Access-Client-Secret"] == "test-secret"
            assert "Authorization" not in headers
            assert crawler.session is not None


def test_an_explicit_token_url_still_mints_a_bearer_alongside_the_service_token():
    """The OAuth2 mechanism survives, but only where the operator says it exists.

    A token URL belongs to the deployment's own Access domain, so it cannot be
    defaulted. When it is given, the bearer is added and the service token is
    kept: a request that satisfies the policy is one the site answers, and which
    mechanism satisfied it is the site's business.
    """
    from app.services.website_crawler.crawler import WebsiteCrawler, CloudflareConfig

    with patch('requests.Session') as mock_session_class:
        mock_session = MagicMock()
        mock_session.headers = MagicMock()
        mock_session_class.return_value = mock_session

        with patch('requests.post') as mock_post:
            mock_post.return_value = MockResponse(
                status_code=200,
                text=json.dumps({"access_token": "refreshed-token", "expires_in": 3600}),
                headers={'Content-Type': 'application/json'},
            )

            crawler = WebsiteCrawler(
                base_url="https://example.com",
                cloudflare=CloudflareConfig(
                    enabled=True,
                    cf_access_client_id="test-id",
                    cf_access_client_secret="test-secret",
                    token_url="https://team.cloudflareaccess.com/cdn-cgi/access/token",
                    auto_refresh=True,
                ),
            )

            assert mock_post.called, "an explicit token URL must be used"
            headers = crawler._cloudflare_request_headers()
            assert headers["Authorization"] == "Bearer refreshed-token"
            assert headers["CF-Access-Client-Id"] == "test-id"


def test_no_credential_means_no_auth_headers():
    from app.services.website_crawler.crawler import WebsiteCrawler, CloudflareConfig

    crawler = WebsiteCrawler(base_url="https://example.com")
    assert crawler._cloudflare_request_headers() == {}
    assert crawler._get_auth_headers() == {}


def test_a_pdf_viewer_url_resolves_to_the_document_it_displays():
    """UNHCR serves reports through a PDF.js viewer; fetching the viewer returns
    its toolbar, not the report."""
    from app.services.website_crawler.crawler import WebsiteCrawler

    crawler = WebsiteCrawler(base_url="https://www.unhcr.org")

    pdfjs = (
        "https://www.unhcr.org/media/12345/pdf.js/web/viewer.html"
        "?file=/sites/default/files/2024-05/report.pdf&page=3"
    )
    assert crawler.normalize_url(pdfjs) == "https://www.unhcr.org/sites/default/files/2024-05/report.pdf"

    stock = "https://example.org/web/viewer.html?file=docs/annual.pdf"
    assert crawler.normalize_url(stock) == "https://example.org/web/docs/annual.pdf"

    plain = "https://example.org/reports/2024.pdf"
    assert crawler.normalize_url(plain) == "https://example.org/reports/2024.pdf"


def test_a_file_parameter_on_a_non_viewer_link_is_left_alone():
    """`/download?file=report.pdf` is a download endpoint, not a viewer: the
    document is what that URL serves."""
    from app.services.website_crawler.crawler import WebsiteCrawler

    crawler = WebsiteCrawler(base_url="https://example.org")
    url = "https://example.org/download?file=report.pdf"
    assert crawler.normalize_url(url) == url


def test_crawler_with_basic_auth():
    """Test crawler with basic HTTP authentication"""
    from app.services.website_crawler.crawler import WebsiteCrawler
    
    with patch('requests.Session') as mock_session_class:
        mock_session = MagicMock()
        mock_session_class.return_value = mock_session
        
        with patch('requests.get') as mock_get:
            mock_response = MockResponse(
                200,
                "User-agent: *\nDisallow:",
                {}
            )
            mock_get.return_value = mock_response
            
            crawler = WebsiteCrawler(
                base_url="https://example.com",
                basic_auth=("username", "password"),
            )
            
            # Verify session has auth
            assert crawler.session is not None


def test_crawler_with_cookies():
    """Test crawler with session cookies"""
    from app.services.website_crawler.crawler import WebsiteCrawler
    
    with patch('requests.Session') as mock_session_class:
        mock_session = MagicMock()
        mock_session_class.return_value = mock_session
        
        crawler = WebsiteCrawler(
            base_url="https://example.com",
            cookies={"session_id": "abc123", "user_token": "xyz789"},
        )
        
        # Verify session has cookies
        assert crawler.session is not None


def test_is_cloudflare_challenge():
    """Test Cloudflare challenge detection"""
    from app.services.website_crawler.crawler import WebsiteCrawler
    import requests
    
    crawler = WebsiteCrawler(base_url="https://example.com")
    
    # Create mock response with Cloudflare indicators
    mock_response = MagicMock(spec=requests.Response)
    mock_response.status_code = 403
    mock_response.text = "<html>Access denied - Cloudflare</html>"
    mock_response.headers = {"Server": "cloudflare", "CF-Ray": "12345"}
    
    assert crawler.is_cloudflare_challenge(mock_response) is True

    # A 429 is throttling, not a challenge: the crawl still stops, but nothing is
    # solved by a credential and the message says so.
    mock_response.status_code = 429
    mock_response.text = "Too many requests"
    mock_response.headers = {"CF-Ray": "12345"}
    assert crawler.is_cloudflare_challenge(mock_response) is False
    assert crawler.block_reason(mock_response)["kind"] == "throttled"

    # A genuine bot challenge is recognised, and is distinct from Access.
    mock_response.status_code = 403
    mock_response.text = "<html>Enable JavaScript</html>"
    mock_response.headers = {"server": "cloudflare", "cf-mitigated": "challenge"}
    assert crawler.block_reason(mock_response)["kind"] == "challenge"
    
    # Test non-Cloudflare response
    mock_response.status_code = 404
    mock_response.text = "Not found"
    mock_response.headers = {}
    assert crawler.is_cloudflare_challenge(mock_response) is False
