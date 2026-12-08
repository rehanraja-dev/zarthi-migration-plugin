package com.demo.dto.graphql;

public class DemoWriteDTO {
    @Data
    @Builder
    public static class MismatchRequest {
        private List<Long> requestId;
    }
}
