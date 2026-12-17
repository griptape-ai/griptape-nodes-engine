- The built-in chat no longer sends `library` to `CreateNodeRequest`. Its instructions now say that
  `CreateNodeRequest` takes `specific_library_name`, while `DescribeNodeTypeRequest` and
  `ListNodeTypesInLibraryRequest` take `library`.
