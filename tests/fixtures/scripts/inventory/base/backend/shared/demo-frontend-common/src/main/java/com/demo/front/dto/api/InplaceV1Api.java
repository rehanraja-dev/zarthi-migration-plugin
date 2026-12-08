package com.demo.front.dto.api;

public interface InplaceV1Api {
    @RequestMapping(method = RequestMethod.POST, value = "/inplace/a/v0.0.1")
    default ResponseEntity<A> aV001Post(@RequestBody AReq req) {
        return new ResponseEntity<>(HttpStatus.NOT_IMPLEMENTED);
    }

    @RequestMapping(method = RequestMethod.GET, value = "/inplace/b/v0.0.1")
    default ResponseEntity<B> bV001Get() {
        return new ResponseEntity<>(HttpStatus.NOT_IMPLEMENTED);
    }
}
