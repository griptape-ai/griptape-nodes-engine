- Rounded Image Preview Generation uses OpenImageIO when installed, with support for sources such
  as OpenEXR, Radiance HDR and DPX. PNG and WebP keep source transparency, including from GIFs.
  PNG previews keep the precision of 16-bit sources. Rounded previews omit source metadata such as
  GPS and author tags, and PNG retains a compatible ICC profile when the colour space is unchanged.
  OpenEXR files containing only an alpha channel render as black with the source transparency.
  Rounded JPEG previews keep the white background next to bright HDR edges when resized and
  where HDR images contain invalid opacity samples.
