package com.demo.service;

@Service
public class DemoService {
    public ListResponse list(ListRequest req) {
        String url = ServiceUrls.getDatabaseServiceUrl(DatabaseApi.PATH_LIST);
        return webClient.post(url, req, ListResponse.class);
    }

    public String helper(Long id) {
        return "x" + id;
    }
}
