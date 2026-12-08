package com.demo.front.dto.api;

import org.springframework.web.bind.annotation.RequestMapping;

@Validated
@Tag(name = "DemoV1", description = "demo (routes)")
@RequestMapping("${openapi.demo.base-path:}")
public interface DemoV1Api {

    String PATH_LIST_V001_POST = "/demo/list/v0.0.1";
    /**
     * POST /demo/list/v0.0.1 : list (paged)
     */
    @Operation(
            operationId = "listV001Post",
            summary = "List (paged)",
            responses = { @ApiResponse(responseCode = "200", description = "ok (200)") }
    )
    @RequestMapping(
            method = RequestMethod.POST,
            value = DemoV1Api.PATH_LIST_V001_POST,
            produces = { "application/json" },
            consumes = { "application/json" }
    )
    default ResponseEntity<ListResponse> listV001Post(
            @Parameter(name = "ListRequest", description = "") @Valid @RequestBody ListRequest listRequest
    ) {
        String exampleString = "{ \"a\" : \"(not a method)\" }";
        return new ResponseEntity<>(HttpStatus.NOT_IMPLEMENTED);
    }

    @RequestMapping(method = RequestMethod.GET, value = "/demo/{id}/overview/v0.0.1", produces = { "application/json" })
    default ResponseEntity<Overview> overviewV001Get(@PathVariable("id") Long id) {
        return new ResponseEntity<>(HttpStatus.NOT_IMPLEMENTED);
    }

    String PATH_EXPORT_V001_GET = "/demo/{id}/export/v0.0.1";
    @RequestMapping(
        method = RequestMethod.GET,
        value = DemoV1Api.PATH_EXPORT_V001_GET
    )
    default ResponseEntity<Resource> exportV001Get(@PathVariable("id") Long id) {
        return new ResponseEntity<>(HttpStatus.NOT_IMPLEMENTED);
    }

    String PATH_MIXED_V001_POST = "/demo/mixed/v0.0.1";
    @RequestMapping(
        method = RequestMethod.POST,
        value = DemoV1Api.PATH_MIXED_V001_POST
    )
    default ResponseEntity<Mixed> mixedV001Post(@Valid @RequestBody MixedRequest mixedRequest) {
        return new ResponseEntity<>(HttpStatus.NOT_IMPLEMENTED);
    }
}
