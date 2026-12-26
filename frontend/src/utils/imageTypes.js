/**
 * Image files the browser can display, by extension.
 *
 * The same types as IMAGE_EXTENSIONS in atlas/modules/mcp_tools/mcp_image_content.py.
 */
export const IMAGE_MIME_TYPES = {
  png: 'image/png',
  jpg: 'image/jpeg',
  jpeg: 'image/jpeg',
  gif: 'image/gif',
  svg: 'image/svg+xml',
  webp: 'image/webp',
  bmp: 'image/bmp',
}

export const IMAGE_EXTENSIONS = Object.keys(IMAGE_MIME_TYPES)
