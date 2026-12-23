class Texmini < Formula
  include Language::Python::Virtualenv

  desc "Real TeX Live without distribution management for humans and AI agents"
  homepage "https://github.com/alexmill/texMini"
  url "https://files.pythonhosted.org/packages/source/t/texmini/texmini-0.8.1.tar.gz"
  sha256 "ef9b7f40682ad008bac88d0e054b8a602978ff1bf9c276e84fe8d7d7ed9f7bf8"
  license "MIT"

  depends_on "python@3.12"

  resource "pygments" do
    url "https://files.pythonhosted.org/packages/c3/b2/bc9c9196916376152d655522fdcebac55e66de6603a76a02bca1b6414f6c/pygments-2.20.0.tar.gz"
    sha256 "6757cd03768053ff99f3039c1a36d6c0aa0b263438fcab17520b30a303a82b5f"
  end

  def install
    virtualenv_install_with_resources
  end

  test do
    assert_match version.to_s, shell_output("#{bin}/texmini --version")
    assert_match "Usage: texmini", shell_output("#{bin}/texmini --help")
  end
end
