"""
YouTube metadata formatting module.

Generates YouTube-ready metadata files for rendered video clips.
"""
import os


def format_youtube_metadata(title: str, description: str, tags: str) -> str:
    """
    Format clip metadata in YouTube upload-ready format.

    Args:
        title: Video title (max 100 chars for YouTube Shorts)
        description: Video description (max 5000 chars)
        tags: Hashtags string (can be # separated or space separated)

    Returns:
        Formatted metadata string ready for file write
    """
    # Clean and truncate title
    clean_title = title.strip()[:100]

    # Clean and truncate description
    clean_desc = description.strip()
    if len(clean_desc) > 5000:
        clean_desc = clean_desc[:4997] + "..."

    # Format hashtags (ensure space-separated, preserve # prefix)
    # Handle case where tags are empty
    if not tags or not tags.strip():
        clean_tags = ""
    else:
        # Replace any sequence of # with space + #
        clean_tags = tags.replace('#', ' #').strip()
        # Ensure it starts with # (remove leading space if added)
        if clean_tags and not clean_tags.startswith('#'):
            clean_tags = '#' + clean_tags
        # Clean up any double spaces that might have been created
        while '  ' in clean_tags:
            clean_tags = clean_tags.replace('  ', ' ')

    # Build metadata string
    metadata = f"Title:\n{clean_title}\n\n"
    metadata += f"Description:\n{clean_desc}\n\n"
    metadata += f"Tags:\n{clean_tags}\n"

    return metadata


def save_metadata_file(output_id: str, title: str, description: str, tags: str, output_dir: str) -> str:
    """
    Save metadata to file with standard naming convention.

    Args:
        output_id: Clip identifier (e.g., "17863617846559408_sh1")
        title: Video title
        description: Video description
        tags: Hashtags
        output_dir: Directory to save file

    Returns:
        Path to created metadata file
    """
    metadata_content = format_youtube_metadata(title, description, tags)
    metadata_path = os.path.join(output_dir, f"{output_id}_metadata.txt")

    with open(metadata_path, 'w', encoding='utf-8') as f:
        f.write(metadata_content)

    return metadata_path
