class Cloaken < Formula
  desc "Hide macOS apps from Dock/Cmd+Tab by toggling LSUIElement"
  homepage "https://github.com/woxidi/cloaken"
  url "https://github.com/woxidi/cloaken/archive/refs/tags/v0.3.0.tar.gz"
  sha256 "38ef8f1c01cd07aaf0c733bfa29f05e3d3878535b64be8162862a31f1ef834ef"
  license "MIT"
  head "https://github.com/woxidi/cloaken.git", branch: "main"

  depends_on :macos
  depends_on "python@3.12"

  def install
    bin.install "cloaken.py" => "cloaken"
  end

  test do
    help_output = shell_output("#{bin}/cloaken --help")
    assert_match "LSUIElement", help_output
    assert_match "APP_PATH", help_output
    version_output = shell_output("#{bin}/cloaken --version")
    assert_match(build.head? ? "cloaken" : version.to_s, version_output)
  end
end
