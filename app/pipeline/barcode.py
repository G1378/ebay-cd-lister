def read(im):
    """Decoded 1D/2D barcodes, or [] (including when zxing-cpp is unavailable)."""
    try:
        import zxingcpp
        return sorted({b.text for b in zxingcpp.read_barcodes(im) if b.text.isdigit() and 8 <= len(b.text) <= 14})
    except Exception:
        return []
