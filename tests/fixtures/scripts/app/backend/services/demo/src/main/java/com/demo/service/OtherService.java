package com.demo.service;

public class OtherService {
    // "demo-list" in a comment does not count
    public Object direct() {
        return client.executeQueryByDocumentName("demo-list", Map.of(), Object.class);
    }
}
