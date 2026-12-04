- Rounded Image Preview Generation uses OpenImageIO when installed, with support for sources such
  as OpenEXR, Radiance HDR and DPX. PNG and WebP keep source transparency, including from GIFs.
  PNG previews keep the precision of 16-bit sources. Rounded previews omit source metadata such as
  GPS and author tags. PNG keeps compatible embedded ICC profiles; JPEG and WebP convert profiled
  colours to sRGB. OpenEXR files containing only an alpha channel render as black with the source
  transparency. Rounded JPEG previews keep the white background when half-float highlights are
  resized and where HDR images contain invalid opacity samples. Standard thumbnails and rounded
  previews of animated WebP show the first frame on its full canvas.
