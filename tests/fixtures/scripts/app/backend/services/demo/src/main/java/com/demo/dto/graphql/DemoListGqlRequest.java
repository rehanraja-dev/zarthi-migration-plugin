package com.demo.dto.graphql;

import com.fasterxml.jackson.annotation.JsonProperty;
import lombok.Builder;
import lombok.Data;

@Data
@Builder
public class DemoListGqlRequest {
    private static final long serialVersionUID = 1L;
    private List<String> ids;
    @JsonProperty("owner")
    private String ownerUuid;
    private Integer first;
    private String unusedExtra; // not in the document

    public String describe() {
        String inner = "private String notAField;";
        return inner;
    }

    @Data
    public static class Nested {
        private Long nestedOnly;
    }
}
