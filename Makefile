.PHONY: test install uninstall package clean

test:
	python3 tests/test_bridge.py
	python3 tests/test_wbctl.py

install:
	./install.sh

uninstall:
	./uninstall.sh

package:
	makepkg -f

clean:
	rm -rf pkg src/pkg *.pkg.tar.zst __pycache__ tests/__pycache__ src/__pycache__
