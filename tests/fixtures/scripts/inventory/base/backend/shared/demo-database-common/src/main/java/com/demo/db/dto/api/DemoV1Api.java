package com.demo.db.dto.api;

public interface DemoV1Api {
    String PATH_LIST_V001_POST = "/database/demo/list/v0.0.1";
    @RequestMapping(method = RequestMethod.POST, value = DemoV1Api.PATH_LIST_V001_POST)
    default ResponseEntity<ListResponse> listV001Post(@RequestBody ListRequest listRequest) {
        return new ResponseEntity<>(HttpStatus.NOT_IMPLEMENTED);
    }
}
