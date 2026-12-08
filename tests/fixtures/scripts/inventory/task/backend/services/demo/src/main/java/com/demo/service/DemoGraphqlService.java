package com.demo.service;

@Service
public class DemoGraphqlService {
    @Autowired
    private DemoService demoService;

    public Overview overview(Long id) {
        String note = "getDatabaseServiceUrl is not called here";
        return client.executeQueryByDocumentName("demo-overview", Map.of("id", id), Overview.class);
    }

    public ListResponse list(ListRequest req) {
        return client.executeQueryByDocumentName("demo-list", req, ListResponse.class);
    }

    public Mixed mixed(MixedRequest r) {
        return build(r);
    }

    private Mixed build(MixedRequest r) {
        return new Mixed(demoService.helper(r.getId()));
    }
}
