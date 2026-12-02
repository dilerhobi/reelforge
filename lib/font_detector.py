"""
Cross-platform font detection module.

Provides functionality to detect and locate system fonts on macOS and Linux.
"""

import os
import sys
from typing import Optional


def detect_system_font(font_family: Optional[str] = None, bold: bool = True) -> str:
    """
    Detect and return path to a system font file.

    Searches platform-specific font directories for TrueType fonts.
    Prioritizes bold variants and preferred font families.

    Args:
        font_family: Preferred font family name (e.g., 'DejaVu Sans', 'Arial')
        bold: Whether to prefer bold variant (default: True)

    Returns:
        Absolute path to font file (.ttf)

    Raises:
        RuntimeError: If no suitable font found

    Examples:
        >>> font_path = detect_system_font()  # Returns any bold font
        >>> font_path = detect_system_font(font_family='DejaVu Sans')  # Prefer DejaVu Sans Bold
        >>> font_path = detect_system_font(font_family='Arial', bold=False)  # Prefer Arial Regular
    """
    # Platform-specific font search paths
    if sys.platform == 'darwin':  # macOS
        search_paths = [
            '/System/Library/Fonts/',
            '/Library/Fonts/',
            os.path.expanduser('~/Library/Fonts/')
        ]
    elif sys.platform.startswith('linux'):  # Linux
        search_paths = [
            '/usr/share/fonts/',
            '/usr/local/share/fonts/',
            os.path.expanduser('~/.fonts/')
        ]
    else:
        # Fallback for other platforms (Windows, etc.)
        search_paths = [
            '/usr/share/fonts/',
        ]

    # Build preference list
    preferred_names = []

    if font_family:
        # Normalize font family name for matching
        family_normalized = font_family.replace(' ', '').lower()
        if bold:
            preferred_names.extend([
                f"{family_normalized}-bold",
                f"{family_normalized}bold",
                f"{family_normalized}-b",
            ])
        preferred_names.append(family_normalized)

    # Default font preferences (fallback order)
    if bold:
        default_preferences = [
            'dejavusans-bold',
            'dejavusansbold',
            'arial-bold',
            'arialbold',
            'helvetica-bold',
            'helveticabold',
            'liberation-sans-bold',
            'bold',  # Any font with "bold" in name
        ]
    else:
        default_preferences = [
            'dejavusans',
            'arial',
            'helvetica',
            'liberation-sans',
        ]

    preferred_names.extend(default_preferences)

    # Search for fonts
    found_fonts = []

    try:
        for search_path in search_paths:
            if not os.path.exists(search_path):
                continue

            try:
                for root, dirs, files in os.walk(search_path):
                    for filename in files:
                        if filename.lower().endswith(('.ttf', '.TTF')):
                            font_path = os.path.join(root, filename)
                            found_fonts.append(font_path)
            except OSError as e:
                # Handle permission errors gracefully - continue searching other paths
                continue

    except OSError as e:
        # If all paths fail, we'll try to return best effort
        pass

    # No fonts found at all
    if not found_fonts:
        raise RuntimeError(
            "No suitable font found. Please install DejaVu Sans, Arial, or Helvetica fonts. "
            f"Searched paths: {', '.join(search_paths)}"
        )

    # Score and rank fonts by preference
    def score_font(font_path: str) -> int:
        """Score a font based on preference list (higher = better)"""
        filename_lower = os.path.basename(font_path).lower()
        filename_normalized = filename_lower.replace('.ttf', '').replace('-', '').replace('_', '')

        # Check against preferred names (earlier in list = higher score)
        for i, pref in enumerate(preferred_names):
            if pref in filename_normalized:
                return 1000 - i  # Higher score for earlier preferences

        return 0  # No match

    # Sort by score (highest first)
    found_fonts_scored = [(score_font(f), f) for f in found_fonts]
    found_fonts_scored.sort(reverse=True, key=lambda x: x[0])

    # Return highest scored font that actually exists
    for score, font_path in found_fonts_scored:
        if os.path.exists(font_path):
            return font_path

    # Fallback: return first font that exists
    for font_path in found_fonts:
        if os.path.exists(font_path):
            return font_path

    # Should not reach here, but handle gracefully
    raise RuntimeError(
        "Font files found but none accessible. Please check file permissions."
    )
