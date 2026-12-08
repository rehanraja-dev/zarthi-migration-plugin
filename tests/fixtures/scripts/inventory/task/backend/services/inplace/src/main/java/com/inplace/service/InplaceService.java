package com.inplace.service;

@Service
public class InplaceService {
    public A a(AReq req) {
        return fetch(req);
    }

    private A fetch(AReq req) {
        return PostgraphileHelper.executeGraphQl(client, interceptor, appId, "inplace-a", req, A.class);
    }

    public B b() {
        return PostgraphileHelper.executeGraphQl(client, interceptor, appId, "inplace-b", null, B.class);
    }
}
