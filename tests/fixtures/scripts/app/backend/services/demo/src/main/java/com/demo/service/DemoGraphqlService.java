package com.demo.service;

@Service
public class DemoGraphqlService {
    private static final String DOC_LIST = "demo-list";
    private static final String DOC_MISMATCH = "demo-mismatch";

    public ListResponse list(List<String> ids) {
        return PostgraphileHelper.executeGraphQl(client, interceptor, appId, DOC_LIST,
                DemoListGqlRequest.builder().ids(ids).build(), ListResponse.class);
    }

    public ListResponse listAgain(DemoListGqlRequest req) {
        return client.executeQueryByDocumentName(DOC_LIST, req, ListResponse.class);
    }

    public ListResponse mismatch(List<Long> ids) {
        return PostgraphileHelper.executeGraphQl(client, interceptor, appId, DOC_MISMATCH,
                DemoWriteDTO.MismatchRequest.builder().requestId(ids).build(), ListResponse.class);
    }
}
